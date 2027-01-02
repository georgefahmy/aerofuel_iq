#!/usr/bin/env python3
"""
cache_warmer.py
Gentle, cross-worker-coordinated background cache warmer for AvGas Map.
Uses AirNav's regional local.html query (~20-40 airports per call) on a slow
interval to keep home airports, demand-queued airports, and a nationwide spatial
grid fresh without triggering live AirNav spikes from public visitors.
"""

from __future__ import annotations

import math
import os
import random
import re
import smtplib
import ssl
import threading
import time
from email import policy as email_policy
from email.message import EmailMessage
from html import escape
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_WARMER_ENABLED = os.environ.get("AIRNAV_WARMER_ENABLED", "1").lower() not in ("0", "false", "no")
DEFAULT_WARMER_INTERVAL_SECONDS = int(os.environ.get("AIRNAV_WARMER_INTERVAL_SECONDS", "600"))  # 10 min
DEFAULT_WARMER_JITTER_RATIO = float(os.environ.get("AIRNAV_WARMER_JITTER_RATIO", "0.35"))
DEFAULT_WARMER_STALE_THRESHOLD_SECONDS = int(os.environ.get("AIRNAV_WARMER_STALE_THRESHOLD_SECONDS", "216000"))  # 60h
DEFAULT_WARMER_GRID_RADIUS_MILES = float(os.environ.get("AIRNAV_WARMER_GRID_RADIUS_MILES", "55.0"))
DEFAULT_WARMER_UNSEARCHED_EVERY_N = int(os.environ.get("AIRNAV_WARMER_UNSEARCHED_EVERY_N", "2"))
DEFAULT_WARMER_FBO_BACKFILL_EVERY_N = int(os.environ.get("AIRNAV_WARMER_FBO_BACKFILL_EVERY_N", "3"))
DEFAULT_WARMER_PRIVATE_EVERY_N = int(os.environ.get("AEROFUEL_WARMER_PRIVATE_EVERY_N", "10"))
DEFAULT_DEMAND_DRAIN_COOLDOWN_SECONDS = float(os.environ.get("AIRNAV_DEMAND_DRAIN_COOLDOWN_SECONDS", "15.0"))
DEFAULT_CIRCUIT_ALERT_AFTER_SECONDS = int(os.environ.get("AIRNAV_CIRCUIT_ALERT_AFTER_SECONDS", "7200"))  # 2h
DEFAULT_NASR_ALERT_FAILURE_THRESHOLD = int(os.environ.get("AIRNAV_NASR_ALERT_FAILURE_THRESHOLD", "3"))
DEFAULT_HEALTH_ALERT_COOLDOWN_SECONDS = int(os.environ.get("AIRNAV_HEALTH_ALERT_COOLDOWN_SECONDS", "43200"))  # 12h
DEFAULT_PII_PRUNE_INTERVAL_SECONDS = int(os.environ.get("AEROFUEL_PII_PRUNE_INTERVAL_SECONDS", "21600"))  # 6h
CA_AIRNAV_HUB_STALE_SECONDS = 7 * 86400  # 7 days max selective AirNav refresh for allowlisted CA hubs
try:
    from .db import get_default_db_path, prune_expired_pii_and_tokens
except ImportError:
    from db import get_default_db_path, prune_expired_pii_and_tokens
try:
    from .ca_fuel_feed import (
        CA_AIRNAV_HUB_ALLOWLIST,
        CA_FUEL_SYNC_INTERVAL_SECONDS,
        CanadaFuelStore,
        sync_canada_fuel_feed,
    )
except ImportError:
    from ca_fuel_feed import (
        CA_AIRNAV_HUB_ALLOWLIST,
        CA_FUEL_SYNC_INTERVAL_SECONDS,
        CanadaFuelStore,
        sync_canada_fuel_feed,
    )
_DEFAULT_SYNC_CA_FUEL_FEED = sync_canada_fuel_feed
try:
    from .faa_nasr import (
        DEFAULT_FAA_NASR_AUTO_SYNC,
        DEFAULT_FAA_NASR_CHECK_INTERVAL_SECONDS,
        get_local_nasr_meta,
        refresh_faa_nasr_if_due,
    )
except ImportError:
    from faa_nasr import (
        DEFAULT_FAA_NASR_AUTO_SYNC,
        DEFAULT_FAA_NASR_CHECK_INTERVAL_SECONDS,
        get_local_nasr_meta,
        refresh_faa_nasr_if_due,
    )
try:
    from .faa_sua import clear_sua_cache, get_local_sua_meta, sync_faa_sua_data
except ImportError:
    from faa_sua import clear_sua_cache, get_local_sua_meta, sync_faa_sua_data
_DEFAULT_SYNC_FAA_SUA_DATA = sync_faa_sua_data
try:
    from .ca_airspace import CA_AIRSPACE_SYNC_INTERVAL_SECONDS, sync_canada_airspace
except ImportError:
    from ca_airspace import CA_AIRSPACE_SYNC_INTERVAL_SECONDS, sync_canada_airspace
_DEFAULT_SYNC_CA_AIRSPACE = sync_canada_airspace
CUSTOMS_AOE_SYNC_INTERVAL_SECONDS = 30 * 86400
DEFAULT_WARMER_HOME_AIRPORTS = tuple(
    c.strip().upper()
    for c in os.environ.get(
        "AIRNAV_WARMER_HOME_AIRPORTS",
        "KSQL,KPAO,KHAF,KCVH,E16,KLVK,KMOD,KMRY,KSBA,KVNY,KSEE,KTRK,KBOI,KDEN,KDAL,KBOS,KOSH",
    ).split(",")
    if c.strip()
)


def _haversine_miles(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r_miles = 3958.8
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lam = math.radians(lon2 - lon1)
    a = math.sin(d_phi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(d_lam / 2.0) ** 2
    return 2.0 * r_miles * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


class AirNavCacheWarmer:
    """Background regional cache warmer coordinated via AirNavGuard's SQLite DB."""

    def __init__(
        self,
        airnav_client,
        data_dir: str,
        enabled: Optional[bool] = None,
        interval_seconds: Optional[int] = None,
        stale_threshold_seconds: Optional[int] = None,
        grid_radius_miles: Optional[float] = None,
        home_airports: Optional[Tuple[str, ...]] = None,
        jitter_ratio: Optional[float] = None,
        faa_nasr_check_interval_seconds: Optional[int] = None,
        unsearched_every_n: Optional[int] = None,
        fbo_directory=None,
        fbo_backfill_every_n: Optional[int] = None,
        private_fuel_every_n: Optional[int] = None,
        circuit_alert_after_seconds: Optional[int] = None,
        nasr_alert_failure_threshold: Optional[int] = None,
        health_alert_cooldown_seconds: Optional[int] = None,
    ):
        self.airnav = airnav_client
        self.guard = airnav_client.guard
        self.data_dir = data_dir
        self.db_path = os.path.abspath(
            getattr(airnav_client, "db_path", None)
            or getattr(self.guard, "db_path", None)
            or get_default_db_path(data_dir)
        )
        self._fbo_directory = fbo_directory
        self._lazy_fbo_directory = None
        self.enabled = DEFAULT_WARMER_ENABLED if enabled is None else bool(enabled)
        self.interval_seconds = (
            DEFAULT_WARMER_INTERVAL_SECONDS if interval_seconds is None else max(5, int(interval_seconds))
        )
        raw_jitter = DEFAULT_WARMER_JITTER_RATIO if jitter_ratio is None else float(jitter_ratio)
        self.jitter_ratio = max(0.0, min(0.75, raw_jitter))
        self.faa_nasr_check_interval_seconds = (
            DEFAULT_FAA_NASR_CHECK_INTERVAL_SECONDS
            if faa_nasr_check_interval_seconds is None
            else max(60, int(faa_nasr_check_interval_seconds))
        )
        self.stale_threshold_seconds = (
            DEFAULT_WARMER_STALE_THRESHOLD_SECONDS
            if stale_threshold_seconds is None
            else max(60, int(stale_threshold_seconds))
        )
        self.grid_radius_miles = (
            DEFAULT_WARMER_GRID_RADIUS_MILES if grid_radius_miles is None else max(10.0, float(grid_radius_miles))
        )
        self.home_airports = DEFAULT_WARMER_HOME_AIRPORTS if home_airports is None else tuple(home_airports)
        self.unsearched_every_n = (
            max(0, DEFAULT_WARMER_UNSEARCHED_EVERY_N)
            if unsearched_every_n is None
            else max(0, int(unsearched_every_n))
        )
        self.fbo_backfill_every_n = (
            max(0, DEFAULT_WARMER_FBO_BACKFILL_EVERY_N)
            if fbo_backfill_every_n is None
            else max(0, int(fbo_backfill_every_n))
        )
        self.private_fuel_every_n = (
            max(0, DEFAULT_WARMER_PRIVATE_EVERY_N)
            if private_fuel_every_n is None
            else max(0, int(private_fuel_every_n))
        )
        self.circuit_alert_after_seconds = (
            max(60, DEFAULT_CIRCUIT_ALERT_AFTER_SECONDS)
            if circuit_alert_after_seconds is None
            else max(0, int(circuit_alert_after_seconds))
        )
        self.nasr_alert_failure_threshold = (
            max(1, DEFAULT_NASR_ALERT_FAILURE_THRESHOLD)
            if nasr_alert_failure_threshold is None
            else max(1, int(nasr_alert_failure_threshold))
        )
        self.health_alert_cooldown_seconds = (
            max(60, DEFAULT_HEALTH_ALERT_COOLDOWN_SECONDS)
            if health_alert_cooldown_seconds is None
            else max(0, int(health_alert_cooldown_seconds))
        )

        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._drain_lock = threading.Lock()
        self._drain_running = False
        self.demand_drain_cooldown_seconds = DEFAULT_DEMAND_DRAIN_COOLDOWN_SECONDS
        self.pii_prune_interval_seconds = max(60, int(DEFAULT_PII_PRUNE_INTERVAL_SECONDS))
        self._last_pii_prune_mono: Optional[float] = None
        self._grid_centers: Optional[List[str]] = None
        self._grid_cells: Optional[List[Dict[str, Any]]] = None
        self._grid_sig: Optional[Tuple[int, float]] = None
        self._init_queue_table()

    def _init_queue_table(self) -> None:
        with self.guard._write_tx() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS warmer_queue ("
                "icao TEXT PRIMARY KEY, "
                "queued_at REAL NOT NULL, "
                "hits INTEGER NOT NULL DEFAULT 1)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS warmer_no_fuel_flags ("
                "icao TEXT PRIMARY KEY, "
                "flagged_at REAL NOT NULL, "
                "reason TEXT NOT NULL DEFAULT 'no_fuel_reported')"
            )
            try:
                conn.execute(
                    "INSERT OR IGNORE INTO warmer_no_fuel_flags (icao, flagged_at, reason) "
                    "SELECT icao, cached_at, 'no_fuel_reported' "
                    "FROM airnav_cache WHERE is_negative = 1"
                )
            except Exception:
                pass

    @staticmethod
    def _ident_aliases(icao: str) -> List[str]:
        clean = re.sub(r"[^A-Z0-9]", "", (icao or "").upper().strip())
        if not clean:
            return []
        aliases = [clean]
        if clean.startswith("K") and len(clean) == 4 and clean[1:].isalpha():
            aliases.append(clean[1:])
        elif len(clean) == 3 and clean.isalpha():
            aliases.append("K" + clean)
        return aliases

    def flag_no_fuel(self, icao: str, reason: str = "no_fuel_reported") -> None:
        """Persistently mark an airport as reporting no fuel so the warmer avoids targeting it directly."""
        clean_icao = re.sub(r"[^A-Z0-9]", "", (icao or "").upper().strip())
        if not clean_icao:
            return
        now = time.time()
        with self.guard._write_tx() as conn:
            conn.execute(
                "INSERT INTO warmer_no_fuel_flags (icao, flagged_at, reason) "
                "VALUES (?, ?, ?) "
                "ON CONFLICT(icao) DO UPDATE SET flagged_at = excluded.flagged_at, reason = excluded.reason",
                (clean_icao, now, str(reason or "no_fuel_reported")[:80]),
            )

    def clear_no_fuel_flag(self, icao: str) -> None:
        """Remove an airport's persistent no-fuel flag when fuel becomes available."""
        aliases = self._ident_aliases(icao)
        if not aliases:
            return
        placeholders = ",".join("?" for _ in aliases)
        with self.guard._write_tx() as conn:
            conn.execute(
                f"DELETE FROM warmer_no_fuel_flags WHERE icao IN ({placeholders})",
                tuple(aliases),
            )

    def get_flagged_no_fuel_icaos(self) -> set:
        """Return set of all flagged no-fuel airport idents (expanded with K/3-letter aliases)."""
        conn = self.guard._connect()
        try:
            rows = conn.execute("SELECT icao FROM warmer_no_fuel_flags").fetchall()
        except Exception:
            return set()
        finally:
            conn.close()
        flagged = set()
        for (raw_icao,) in rows:
            for alias in self._ident_aliases(raw_icao):
                flagged.add(alias)
        return flagged

    def enqueue_demand(self, icao: str) -> None:
        """Record visitor demand for an airport so the warmer refreshes it in the background."""
        clean_icao = re.sub(r"[^A-Z0-9]", "", (icao or "").upper().strip())
        if not clean_icao:
            return
        now = time.time()
        try:
            with self.guard._write_tx() as conn:
                conn.execute(
                    "INSERT INTO warmer_queue(icao, queued_at, hits) VALUES (?, ?, 1) "
                    "ON CONFLICT(icao) DO UPDATE SET hits = hits + 1",
                    (clean_icao, now),
                )
        except Exception:
            pass

    def _remove_from_queue(self, icaos: List[str]) -> None:
        clean = [re.sub(r"[^A-Z0-9]", "", (c or "").upper().strip()) for c in icaos if c]
        clean = [c for c in clean if c]
        if not clean:
            return
        with self.guard._write_tx() as conn:
            placeholders = ",".join("?" for _ in clean)
            conn.execute(f"DELETE FROM warmer_queue WHERE icao IN ({placeholders})", tuple(clean))

    def _get_catalog_helpers(self):
        try:
            from . import core
        except ImportError:
            import core
        return core

    def _get_fbo_directory(self):
        """Return the FBO directory store bound to this warmer's SQLite DB (hermetic in tests)."""
        if self._fbo_directory is not None:
            return self._fbo_directory
        core = self._get_catalog_helpers()
        client_db = os.path.abspath(getattr(self.airnav, "db_path", "") or "")
        core_fbo = getattr(core, "fbo_directory", None)
        if core_fbo is not None and client_db and os.path.abspath(getattr(core_fbo, "db_path", "")) == client_db:
            return core_fbo
        if self._lazy_fbo_directory is None and client_db:
            try:
                from .fbo_directory import FBODirectoryStore
            except ImportError:
                from fbo_directory import FBODirectoryStore
            self._lazy_fbo_directory = FBODirectoryStore(client_db)
        return self._lazy_fbo_directory or core_fbo

    @staticmethod
    def _is_us_airport(apt: Optional[Dict[str, Any]]) -> bool:
        """Return True only for US airports (defaults to US when country is omitted in mocks)."""
        if not isinstance(apt, dict):
            return True
        country = (apt.get("country") or "US").strip().upper()
        return country == "US"

    def _is_us_icao(self, icao: str) -> bool:
        """Return False if `icao` resolves in the catalog to a non-US airport (e.g. Canada)."""
        clean = re.sub(r"[^A-Z0-9]", "", (icao or "").upper().strip())
        if not clean:
            return False
        try:
            core = self._get_catalog_helpers()
            matched = self._find_catalog_airport_compat(core, clean, self.data_dir)
            if isinstance(matched, dict):
                return self._is_us_airport(matched)
        except Exception:
            pass
        return True

    def _pick_next_fbo_backfill_target(self, flagged: set) -> Optional[str]:
        """Return the next active-FBO US airport needing single-airport contact backfill."""
        fbo_dir = self._get_fbo_directory()
        if fbo_dir is None:
            return None
        try:
            candidates = fbo_dir.get_airports_needing_contact_backfill(limit=25)
        except Exception:
            return None
        for cand in candidates:
            clean = re.sub(r"[^A-Z0-9]", "", (cand or "").upper().strip())
            if clean and clean not in flagged and self._is_us_icao(clean):
                return clean
        return None

    def _build_grid_cells(self, airports: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        Build deterministic spatial cells over ALL operational US public airports.
        Fuel-bearing airports (cached prices or FAA-reported fuel) anchor each 55-mi cell
        ahead of unsearched fields, while non-fuel nearby fields remain available as members
        for nationwide coverage or if another airport reports no fuel.
        """
        sig = (len(airports or []), float(self.grid_radius_miles))
        if self._grid_cells is not None and self._grid_sig == sig:
            return self._grid_cells

        candidates = []
        for apt in airports or []:
            if not self._is_us_airport(apt):
                continue
            icao = (apt.get("icao") or "").upper().strip()
            lat, lon = apt.get("lat"), apt.get("lon")
            if not icao or lat is None or lon is None:
                continue
            has_fuel = bool(apt.get("fbos")) or (apt.get("best_price") is not None)
            faa_fuel = bool(apt.get("faa_reports_fuel"))
            # Skip airports with neither cached fuel nor FAA-reported fuel as automated warmer hubs
            if not has_fuel and not faa_fuel:
                continue
            prio = 0 if has_fuel else 1
            candidates.append((prio, icao, float(lat), float(lon)))

        candidates.sort(key=lambda item: (item[0], item[1]))
        cells: List[Dict[str, Any]] = []
        radius = self.grid_radius_miles

        for prio, icao, lat, lon in candidates:
            placed = False
            for cell in cells:
                if _haversine_miles(lat, lon, cell["lat"], cell["lon"]) <= radius:
                    cell["members"].append((icao, prio))
                    placed = True
                    break
            if not placed:
                cells.append({
                    "lat": lat,
                    "lon": lon,
                    "members": [(icao, prio)],
                })

        self._grid_cells = cells
        self._grid_sig = sig
        self._grid_centers = [cell["members"][0][0] for cell in cells if cell.get("members")]
        return cells

    def _build_grid_centers(self, airports: List[Dict[str, Any]]) -> List[str]:
        """Backward-compatible wrapper returning primary hub ICAO per spatial cell."""
        cells = self._build_grid_cells(airports)
        return [cell["members"][0][0] for cell in cells if cell.get("members")]

    def _is_stale_or_missing(self, icao: str) -> Tuple[bool, float]:
        entry = self.airnav.get_cache_entry(icao)
        if not entry:
            return True, float("inf")
        age = float(entry["age_seconds"])
        return bool(entry.get("is_expired")) or (age >= self.stale_threshold_seconds), age

    def _is_ca_hub_eligible_for_airnav(self, icao: str) -> bool:
        """
        Return True ONLY for allowlisted Canadian AirNav hubs (CYVR, CYYZ, CZBB)
        when their AirNav cache entry is missing or older than 7 days AND they
        lack a fresh (<= 90d) 100ll.ca or Direct FBO quote.
        """
        clean = re.sub(r"[^A-Z0-9]", "", (icao or "").upper().strip())
        if clean not in CA_AIRNAV_HUB_ALLOWLIST:
            return False

        entry = self.airnav.get_cache_entry(clean)
        if entry:
            data = entry.get("data") or {}
            if "direct fbo" in str(data.get("source") or "").lower():
                return False
            age = float(entry.get("age_seconds", float("inf")))
            if age < CA_AIRNAV_HUB_STALE_SECONDS:
                return False

        try:
            ca_store = CanadaFuelStore(self.db_path)
            ca_rec = ca_store.get_record(clean)
            if isinstance(ca_rec, dict) and ca_rec.get("fbos"):
                freshness = str(ca_rec.get("freshness") or ca_rec.get("ca_freshness") or "").lower()
                if freshness == "fresh":
                    return False
        except Exception:
            pass

        return True

    def _pick_next_ca_hub_target(
        self,
        all_airports: List[Dict[str, Any]],
        flagged: set,
    ) -> Optional[str]:
        """Pick an allowlisted CA hub present in the catalog that is eligible for selective AirNav refresh."""
        catalog_ca_hubs = {
            (a.get("icao") or "").upper().strip()
            for a in (all_airports or [])
            if isinstance(a, dict)
            and (a.get("country") or "US").strip().upper() == "CA"
            and (a.get("icao") or "").upper().strip() in CA_AIRNAV_HUB_ALLOWLIST
        }
        for hub in sorted(catalog_ca_hubs):
            if hub in flagged:
                continue
            if self._is_ca_hub_eligible_for_airnav(hub):
                return hub
        return None

    def _pick_next_demand_target(self, flagged: Optional[set] = None) -> Optional[str]:
        """Pick oldest unflagged stale/missing item from warmer_queue and prune fresh/flagged entries."""
        flagged_set = flagged if flagged is not None else self.get_flagged_no_fuel_icaos()
        conn = self.guard._connect()
        try:
            queued_rows = conn.execute(
                "SELECT icao FROM warmer_queue ORDER BY queued_at ASC, hits DESC"
            ).fetchall()
        finally:
            conn.close()

        prune_from_queue = []
        picked: Optional[str] = None
        for (q_icao,) in queued_rows:
            if q_icao in flagged_set:
                prune_from_queue.append(q_icao)
                continue
            if not self._is_us_icao(q_icao):
                if self._is_ca_hub_eligible_for_airnav(q_icao):
                    picked = q_icao
                    break
                prune_from_queue.append(q_icao)
                continue
            is_stale, _age = self._is_stale_or_missing(q_icao)
            if is_stale:
                picked = q_icao
                break
            prune_from_queue.append(q_icao)
        if prune_from_queue:
            self._remove_from_queue(prune_from_queue)
        return picked

    def _load_cache_freshness_index(self) -> Dict[str, Tuple[float, int]]:
        """Bulk-load (cached_at, is_negative) keyed by ICAO & aliases in one SQLite read."""
        conn = self.guard._connect()
        try:
            rows = conn.execute(
                "SELECT icao, faa, cached_at, is_negative FROM airnav_cache"
            ).fetchall()
        except Exception:
            return {}
        finally:
            conn.close()

        idx: Dict[str, Tuple[float, int]] = {}
        for row_icao, row_faa, cached_at, is_neg in rows:
            val = (float(cached_at or 0.0), int(is_neg or 0))
            for k in (row_icao, row_faa):
                for alias in self._ident_aliases(k):
                    prev = idx.get(alias)
                    if prev is None or val[0] > prev[0]:
                        idx[alias] = val
        return idx

    def _is_airport_unsearched(
        self,
        apt: Dict[str, Any],
        cache_idx: Dict[str, Tuple[float, int]],
        flagged: set,
    ) -> bool:
        """Return True if a US FAA-fuel airport has never been verified and has no known fuel/no-fuel state."""
        if not self._is_us_airport(apt):
            return False
        icao = (apt.get("icao") or "").upper().strip()
        if not icao or apt.get("lat") is None or apt.get("lon") is None:
            return False
        if not apt.get("faa_reports_fuel"):
            return False
        if apt.get("fbos") or apt.get("best_price") is not None or apt.get("no_fuel_reported"):
            return False
        faa = (apt.get("faa") or "").upper().strip()
        keys = set(self._ident_aliases(icao))
        if faa:
            keys.update(self._ident_aliases(faa))
        if any(k in flagged or k in cache_idx for k in keys):
            return False
        return True

    def _collect_unsearched_buckets(
        self,
        airports: List[Dict[str, Any]],
        cache_idx: Dict[str, Tuple[float, int]],
        flagged: set,
    ) -> Tuple[List[str], List[str], List[str]]:
        """Partition unsearched airports into (faa_fuel, civilian_no_fuel, military_no_fuel)."""
        faa_fuel: List[str] = []
        civ_no_fuel: List[str] = []
        mil_no_fuel: List[str] = []
        for apt in airports or []:
            if not self._is_airport_unsearched(apt, cache_idx, flagged):
                continue
            icao = (apt.get("icao") or "").upper().strip()
            if apt.get("faa_reports_fuel"):
                faa_fuel.append(icao)
            elif apt.get("facility_type") == "military":
                mil_no_fuel.append(icao)
            else:
                civ_no_fuel.append(icao)
        return faa_fuel, civ_no_fuel, mil_no_fuel

    def _pick_next_unsearched_target(
        self,
        airports: List[Dict[str, Any]],
        cache_idx: Dict[str, Tuple[float, int]],
        flagged: set,
    ) -> Optional[str]:
        """Pick one random unsearched airport, prioritizing FAA-fuel fields before no-fuel confirmations."""
        faa_fuel, civ_no_fuel, mil_no_fuel = self._collect_unsearched_buckets(airports, cache_idx, flagged)
        for bucket in (faa_fuel, civ_no_fuel, mil_no_fuel):
            if bucket:
                return random.choice(bucket)
        return None

    def _pick_next_private_fuel_target(
        self,
        private_airports: List[Dict[str, Any]],
        cache_idx: Dict[str, Tuple[float, int]],
        flagged: set,
    ) -> Optional[str]:
        """Select a stale or unsearched private airport with FAA-reported fuel or active pilot reports."""
        if not private_airports:
            return None
        now = time.time()
        unsearched: List[str] = []
        stale: List[Tuple[float, str]] = []
        for apt in private_airports:
            if not self._is_us_airport(apt):
                continue
            if not (apt.get("faa_reports_fuel") or apt.get("has_pilot_reports")):
                continue
            icao = (apt.get("icao") or "").upper().strip()
            if not icao or apt.get("lat") is None or apt.get("lon") is None:
                continue
            faa = (apt.get("faa") or "").upper().strip()
            keys = set(self._ident_aliases(icao))
            if faa:
                keys.update(self._ident_aliases(faa))
            if any(k in flagged for k in keys):
                continue

            c_info = None
            for k in keys:
                if k in cache_idx:
                    cand = cache_idx[k]
                    if c_info is None or cand[0] > c_info[0]:
                        c_info = cand

            if c_info is None:
                unsearched.append(icao)
            else:
                c_at, is_neg = c_info
                age = max(0.0, now - c_at)
                if (not is_neg or apt.get("has_pilot_reports")) and age >= self.stale_threshold_seconds:
                    stale.append((age, icao))

        if unsearched:
            return random.choice(unsearched)
        if stale:
            stale.sort(key=lambda item: item[0], reverse=True)
            top_k = min(8, len(stale))
            return random.choice(stale[:top_k])[1]
        return None

    def _get_runs_total(self) -> int:
        conn = self.guard._connect()
        try:
            return int(self.guard._get_kv(conn, "warmer_runs", "0") or 0)
        except Exception:
            return 0
        finally:
            conn.close()

    def pick_next_target(self) -> Tuple[Optional[str], str]:
        """
        Choose the next unflagged airport to refresh regionally:
          Tier 1: Oldest unflagged stale item in demand queue
          Tier 2: Random unflagged stale home airport
          Tier 3 (interleaved): Unsearched airport verification audit (every Nth run)
          Tier 4: Nationwide spatial cell using best unflagged nearby airport
          Tier 5: Remaining unsearched airport audit when nationwide grid is fresh
        """
        flagged = self.get_flagged_no_fuel_icaos()

        # Tier 1: Demand queue
        q_icao = self._pick_next_demand_target(flagged=flagged)
        if q_icao:
            return q_icao, "demand_queue"

        # Tier 2: Home-region priority airports (randomized across unflagged stale US candidates)
        stale_homes = []
        for h_icao in self.home_airports:
            if h_icao in flagged or not self._is_us_icao(h_icao):
                continue
            is_stale, _age = self._is_stale_or_missing(h_icao)
            if is_stale:
                stale_homes.append(h_icao)
        if stale_homes:
            return random.choice(stale_homes), "home_region"

        # Load catalog + cache freshness once for interleaved tiers and nationwide spatial cells
        core = self._get_catalog_helpers()
        catalog = core.load_catalog(directory=self.data_dir, force_reload=False) or {}
        all_catalog_airports = catalog.get("airports", [])
        airports = [a for a in all_catalog_airports if self._is_us_airport(a)]
        cache_idx = self._load_cache_freshness_index()
        runs_total = self._get_runs_total()

        # Interleaved FBO Contact Backfill: fetch 1 single-airport AirNav page every Nth run
        # to enrich missing FBO phone/email/website details and retire each airport once checked.
        if self.fbo_backfill_every_n > 0:
            should_backfill = (
                (self.fbo_backfill_every_n == 1)
                or (runs_total > 0 and (runs_total % self.fbo_backfill_every_n) == 0)
            )
            if should_backfill:
                backfill_icao = self._pick_next_fbo_backfill_target(flagged)
                if backfill_icao:
                    return backfill_icao, "fbo_contact_backfill"

        # Interleaved Private Fuel Audit: gently check FAA-fuel / pilot-reported private airparks
        # every Nth run without starving public airports.
        if self.private_fuel_every_n > 0:
            should_private = (
                (self.private_fuel_every_n == 1)
                or (runs_total > 0 and (runs_total % self.private_fuel_every_n) == 0)
            )
            if should_private:
                priv_cat = core.load_private_catalog(directory=self.data_dir, force_reload=False) or {}
                priv_icao = self._pick_next_private_fuel_target(
                    priv_cat.get("airports", []), cache_idx, flagged
                )
                if priv_icao:
                    return priv_icao, "private_fuel_audit"

        # Interleaved Unsearched Audit: steadily confirm unsearched fields (and refresh nearby fuel prices
        # in the same local.html call) so confirmed no-fuel fields are permanently retired from the cycle.
        if self.unsearched_every_n > 0:
            if runs_total > 0 and (runs_total % self.unsearched_every_n) == 0:
                audit_icao = self._pick_next_unsearched_target(airports, cache_idx, flagged)
                if audit_icao:
                    return audit_icao, "unsearched_audit"

        # Nationwide spatial cells (skips flagged airports, picks nearby alternative in cell)
        cells = self._build_grid_cells(airports)
        now = time.time()

        stale_cells: List[Tuple[int, float, str]] = []
        for cell in cells:
            eligible = [(m_icao, m_prio) for m_icao, m_prio in cell["members"] if m_icao not in flagged]
            if not eligible:
                continue

            # If any eligible positive member in this 55-mi cell is fresh, the cell area is fresh
            cell_fresh = False
            best_member: Optional[Tuple[int, float, str]] = None
            for m_icao, m_prio in eligible:
                c_info = cache_idx.get(m_icao)
                if c_info is not None:
                    c_at, is_neg = c_info
                    age = max(0.0, now - c_at)
                    if not is_neg and age < self.stale_threshold_seconds:
                        cell_fresh = True
                        break
                    # Avoid picking a previously negative airport if unflagged by mistake
                    eff_prio = m_prio if not is_neg else (m_prio + 10)
                else:
                    age = float("inf")
                    eff_prio = m_prio

                # Prefer lower priority bucket (cached fuel -> FAA fuel -> other public), then oldest age
                cand_score = (eff_prio, -age, m_icao)
                if best_member is None or cand_score < (best_member[0], -best_member[1], best_member[2]):
                    best_member = (eff_prio, age, m_icao)

            if cell_fresh or best_member is None:
                continue

            best_prio, best_age, best_icao = best_member
            cell_bucket = 0 if best_prio <= 1 else 1
            stale_cells.append((cell_bucket, best_age, best_icao))

        if stale_cells:
            # Fuel-bearing cells (bucket 0) run before remote unflagged non-fuel strips (bucket 1), oldest first
            min_bucket = min(c[0] for c in stale_cells)
            bucket_cells = [c for c in stale_cells if c[0] == min_bucket]
            bucket_cells.sort(key=lambda item: item[1], reverse=True)
            top_k = min(8, len(bucket_cells))
            _bkt, _picked_age, picked_hub = random.choice(bucket_cells[:top_k])
            return picked_hub, "nationwide_grid"

        # Fallback: when every spatial cell is fresh, continue sweeping any remaining unsearched airports
        if self.unsearched_every_n > 0:
            audit_icao = self._pick_next_unsearched_target(airports, cache_idx, flagged)
            if audit_icao:
                return audit_icao, "unsearched_audit"

        # Fallback: after public cells and public unsearched are fresh, check private FAA-fuel/pilot-reported airparks
        if self.private_fuel_every_n > 0:
            priv_cat = core.load_private_catalog(directory=self.data_dir, force_reload=False) or {}
            priv_icao = self._pick_next_private_fuel_target(
                priv_cat.get("airports", []), cache_idx, flagged
            )
            if priv_icao:
                return priv_icao, "private_fuel_audit"

        # Final fallback: finish any remaining FBO contact backfills when grid & unsearched are done
        if self.fbo_backfill_every_n > 0:
            backfill_icao = self._pick_next_fbo_backfill_target(flagged)
            if backfill_icao:
                return backfill_icao, "fbo_contact_backfill"

        # Selective Canadian AirNav hub fallback (strictly CYVR/CYYZ/CZBB, >7d stale, no fresh 100ll.ca/FBO)
        ca_hub_icao = self._pick_next_ca_hub_target(all_catalog_airports, flagged)
        if ca_hub_icao:
            return ca_hub_icao, "ca_airnav_hub"

        return None, "all_fresh"

    def _compute_next_delay_seconds(self) -> float:
        """Compute randomized delay around interval_seconds with occasional organic breathers."""
        base = float(self.interval_seconds)
        r = self.jitter_ratio
        if r <= 0.0:
            return max(5.0, base)
        delay = base * random.uniform(1.0 - r, 1.0 + r)
        # ~1 in 8 ticks gets an organic longer breather to avoid periodic traffic signatures
        if random.random() < 0.12:
            delay += base * random.uniform(0.45, 1.15)
        return max(5.0, round(delay, 2))

    def _set_warmer_status(
        self,
        status: str,
        target_icao: Optional[str] = None,
        refreshed_count: int = 0,
        update_schedule: bool = True,
    ) -> None:
        now = time.time()
        next_run_at = now + self._compute_next_delay_seconds()
        with self.guard._write_tx() as conn:
            if update_schedule:
                self.guard._set_kv(conn, "warmer_last_run_at", f"{now:.3f}")
                self.guard._set_kv(conn, "warmer_next_run_at", f"{next_run_at:.3f}")
            self.guard._set_kv(conn, "warmer_last_status", status[:120])
            if target_icao:
                self.guard._set_kv(conn, "warmer_last_icao", target_icao)
            if refreshed_count > 0:
                self.guard._inc_kv(conn, "warmer_runs", 1)
                self.guard._inc_kv(conn, "warmer_airports_refreshed", refreshed_count)

    @staticmethod
    def _find_catalog_airport_compat(core, code: str, directory: str) -> Optional[Dict[str, Any]]:
        try:
            return core.find_catalog_airport(code, directory=directory, include_private=True)
        except TypeError:
            return core.find_catalog_airport(code, directory=directory)

    def _warm_target(self, target_icao: str, tier: str, update_schedule: bool = True) -> Dict[str, Any]:
        """Fetch local AirNav fuel data for target_icao, update catalog & no-fuel flags, and clean queue."""
        core = self._get_catalog_helpers()
        try:
            matched_cat = self._find_catalog_airport_compat(core, target_icao, self.data_dir)
            if isinstance(matched_cat, dict) and not self._is_us_airport(matched_cat):
                if target_icao not in CA_AIRNAV_HUB_ALLOWLIST or not self._is_ca_hub_eligible_for_airnav(target_icao):
                    self._remove_from_queue([target_icao])
                    return {
                        "ran": False,
                        "tier": tier,
                        "target_icao": target_icao,
                        "reason": "non_us_airport",
                    }
                parsed = self.airnav.get_airport_fuel(target_icao, force_refresh=True)
                is_stale_fb = not isinstance(parsed, dict) or bool(
                    parsed.get("_stale_fallback") or parsed.get("stale_fallback")
                )
                updated_icaos: List[str] = []
                target_has_fuel = False
                if not is_stale_fb and (parsed.get("fbos") or parsed.get("best_price") is not None):
                    target_has_fuel = True
                    updated_icaos = core.update_stored_fuel_data([parsed], directory=self.data_dir)
                    self.clear_no_fuel_flag(target_icao)
                self._remove_from_queue([target_icao])
                status_msg = f"ok ({tier}: {len(updated_icaos)} updated)"
                self._set_warmer_status(
                    status_msg,
                    target_icao=target_icao,
                    refreshed_count=max(1, len(updated_icaos)),
                    update_schedule=update_schedule,
                )
                return {
                    "ran": not is_stale_fb,
                    "tier": tier,
                    "target_icao": target_icao,
                    "target_has_fuel": target_has_fuel,
                    "updated_count": len(updated_icaos),
                    "updated_icaos": updated_icaos,
                }
            has_pending_pilot_report = False
            has_active_pilot_report = False
            try:
                pr = getattr(core, "pilot_reports", None)
                if pr is not None:
                    if pr.get_quarantined_reports_for_icao(target_icao):
                        has_pending_pilot_report = True
                    if pr.get_active_reports_for_icao(target_icao):
                        has_active_pilot_report = True
            except Exception:
                pass
            faa_flag = (
                bool(
                    matched_cat.get("faa_reports_fuel")
                    or matched_cat.get("has_pilot_reports")
                    or has_pending_pilot_report
                    or has_active_pilot_report
                )
                if isinstance(matched_cat, dict)
                and (
                    "faa_reports_fuel" in matched_cat
                    or "has_pilot_reports" in matched_cat
                    or has_pending_pilot_report
                    or has_active_pilot_report
                )
                else None
            )
            local_res = self.airnav.fetch_local_fuel_prices(
                target_icao,
                force_refresh=True,
                use_cache=True,
                faa_reports_fuel=faa_flag,
            )
            airports_list = (local_res or {}).get("airports") or []
            filtered = [
                a
                for a in airports_list
                if self._find_catalog_airport_compat(
                    core,
                    a.get("icao") or a.get("faa") or "",
                    self.data_dir,
                ) is not None
                or (a.get("icao") or "").upper() == target_icao
            ]
            updated_icaos = []
            is_stale_fb = bool((local_res or {}).get("stale_fallback"))
            if filtered and not is_stale_fb:
                updated_icaos = core.update_stored_fuel_data(filtered, directory=self.data_dir)

            target_has_fuel = False
            if not is_stale_fb:
                target_has_fuel = any(
                    self.airnav._matches_ident(a, target_icao)
                    and (bool(a.get("fbos")) or a.get("best_price") is not None)
                    for a in filtered
                )
                if not target_has_fuel:
                    entry = self.airnav.get_cache_entry(target_icao)
                    if entry and not entry.get("is_negative") and (entry.get("data") or {}).get("fbos"):
                        target_has_fuel = True

                active_pilot_reps = []
                try:
                    pr = getattr(core, "pilot_reports", None)
                    if pr is not None:
                        active_pilot_reps = pr.get_active_reports_for_icao(target_icao) or []
                except Exception:
                    active_pilot_reps = []

                if target_has_fuel:
                    self.clear_no_fuel_flag(target_icao)
                elif active_pilot_reps:
                    # Crowdsourced pilot prices exist: never flag no-fuel or erase pilot prices
                    target_has_fuel = True
                    self.clear_no_fuel_flag(target_icao)
                    try:
                        core.apply_pilot_reports_to_catalog(target_icao, directory=self.data_dir)
                    except Exception:
                        pass
                else:
                    # Ensure target is persistently negative-cached and marked no_fuel_reported in catalog
                    # even when upstream returned an empty response with no exception.
                    if not any(self.airnav._matches_ident(a, target_icao) for a in filtered):
                        neg_rec = self.airnav._build_negative_record(target_icao)
                        self.airnav.save_to_cache(target_icao, neg_rec, negative=True)
                        neg_updated = core.update_stored_fuel_data([neg_rec], directory=self.data_dir)
                        if neg_updated:
                            updated_icaos = list(dict.fromkeys(updated_icaos + neg_updated))
                    self.flag_no_fuel(target_icao, reason="no_fuel_reported")

                if tier == "unsearched_audit":
                    with self.guard._write_tx() as conn:
                        self.guard._inc_kv(conn, "warmer_unsearched_checked", 1)
                        if target_has_fuel:
                            self.guard._inc_kv(conn, "warmer_unsearched_found_fuel", 1)
                        else:
                            self.guard._inc_kv(conn, "warmer_unsearched_no_fuel", 1)

            refreshed = sorted(set([target_icao] + [c for c in updated_icaos if c]))
            self._remove_from_queue(refreshed)
            if tier == "unsearched_audit" and not is_stale_fb:
                outcome = "fuel found" if target_has_fuel else "no fuel confirmed, retired"
                status_msg = f"ok (unsearched_audit: {outcome}; {len(updated_icaos)} updated)"
            elif tier == "private_fuel_audit" and not is_stale_fb:
                outcome = "fuel found" if target_has_fuel else "no feed fuel"
                status_msg = f"ok (private_fuel_audit: {outcome}; {len(updated_icaos)} updated)"
            else:
                status_msg = f"ok ({tier}: {len(updated_icaos)} updated)"
            self._set_warmer_status(
                status_msg,
                target_icao=target_icao,
                refreshed_count=max(1, len(updated_icaos)),
                update_schedule=update_schedule,
            )
            return {
                "ran": True,
                "tier": tier,
                "target_icao": target_icao,
                "target_has_fuel": target_has_fuel,
                "updated_count": len(updated_icaos),
                "updated_icaos": updated_icaos,
            }
        except Exception as exc:
            self._set_warmer_status(
                f"error ({str(exc)[:80]})",
                target_icao=target_icao,
                update_schedule=update_schedule,
            )
            return {
                "ran": False,
                "tier": tier,
                "target_icao": target_icao,
                "reason": "error",
                "error": str(exc),
            }

    def _backfill_fbo_contacts(self, target_icao: str, update_schedule: bool = True) -> Dict[str, Any]:
        """
        Fetch the single-airport AirNav page for target_icao (1 request), sync full FBO
        contact info (phone/email/website/ASRI) into fbo_directory, refresh live prices
        in catalog/cache, and permanently retire target_icao from future contact backfills.
        """
        core = self._get_catalog_helpers()
        fbo_dir = self._get_fbo_directory()

        def _count_contact_fields(icao_code: str) -> int:
            if fbo_dir is None:
                return 0
            total = 0
            for rec in fbo_dir.get_fbos_for_icao(icao_code):
                if rec.get("phone"):
                    total += 1
                if rec.get("email"):
                    total += 1
                if rec.get("website"):
                    total += 1
                if rec.get("unicom_freq"):
                    total += 1
            return total

        before_contacts = _count_contact_fields(target_icao)
        try:
            parsed = self.airnav.get_airport_fuel(target_icao, force_refresh=True)
            is_stale_fb = not isinstance(parsed, dict) or bool(
                parsed.get("_stale_fallback") or parsed.get("stale_fallback")
            )
            if is_stale_fb:
                self._set_warmer_status(
                    "skipped_backfill_stale_fallback",
                    target_icao=target_icao,
                    update_schedule=update_schedule,
                )
                return {
                    "ran": False,
                    "tier": "fbo_contact_backfill",
                    "target_icao": target_icao,
                    "reason": "stale_fallback",
                }

            fbos_synced = 0
            if fbo_dir is not None:
                fbos_synced = fbo_dir.sync_from_airport_record(target_icao, parsed, source="feed")
                fbo_dir.mark_airport_contacts_checked(target_icao)

            updated_icaos: List[str] = []
            if parsed.get("fbos") or parsed.get("best_price") is not None:
                try:
                    updated_icaos = core.update_stored_fuel_data(
                        [parsed], directory=self.data_dir, sync_fbo_directory=False
                    )
                except TypeError:
                    updated_icaos = core.update_stored_fuel_data([parsed], directory=self.data_dir)
                self.clear_no_fuel_flag(target_icao)

            after_contacts = _count_contact_fields(target_icao)
            enriched = after_contacts > before_contacts

            with self.guard._write_tx() as conn:
                self.guard._inc_kv(conn, "warmer_fbo_backfill_checked", 1)
                if enriched:
                    self.guard._inc_kv(conn, "warmer_fbo_backfill_enriched", 1)

            self._remove_from_queue([target_icao] + [c for c in updated_icaos if c])
            outcome = "contacts enriched" if enriched else "checked, retired"
            status_msg = f"ok (fbo_contact_backfill: {outcome}; {fbos_synced} FBO(s))"
            self._set_warmer_status(
                status_msg,
                target_icao=target_icao,
                refreshed_count=max(1, len(updated_icaos)),
                update_schedule=update_schedule,
            )
            return {
                "ran": True,
                "tier": "fbo_contact_backfill",
                "target_icao": target_icao,
                "enriched": enriched,
                "fbos_synced": fbos_synced,
                "updated_count": len(updated_icaos),
                "updated_icaos": updated_icaos,
            }
        except Exception as exc:
            self._set_warmer_status(
                f"error ({str(exc)[:80]})",
                target_icao=target_icao,
                update_schedule=update_schedule,
            )
            return {
                "ran": False,
                "tier": "fbo_contact_backfill",
                "target_icao": target_icao,
                "reason": "error",
                "error": str(exc),
            }

    @staticmethod
    def _resolve_health_alert_recipient() -> str:
        for env_key in ("AEROFUEL_ALERT_EMAIL", "AEROFUEL_FEEDBACK_EMAIL"):
            val = os.environ.get(env_key, "").strip()
            if val:
                return val
        admins = os.environ.get("AEROFUEL_ADMIN_EMAILS", "").strip()
        if admins:
            first = admins.split(",")[0].strip()
            if first:
                return first
        return os.environ.get("SMTP_USER", "").strip()

    def _send_admin_health_alert(
        self,
        alert_kind: str,
        summary: str,
        detail: str = "",
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Send a throttled (12h default cooldown) admin health alert email via configured SMTP."""
        ts_now = time.time() if now is None else float(now)
        conn = self.guard._connect()
        try:
            last_alert_ts = float(self.guard._get_kv(conn, "warmer_last_alert_at", "0") or 0)
        finally:
            conn.close()

        if last_alert_ts > 0 and (ts_now - last_alert_ts) < self.health_alert_cooldown_seconds:
            remaining = int(self.health_alert_cooldown_seconds - (ts_now - last_alert_ts))
            return {"sent": False, "reason": "cooldown", "cooldown_remaining": max(1, remaining)}

        recipient = self._resolve_health_alert_recipient()
        smtp_user = os.environ.get("SMTP_USER", "").strip()
        smtp_pass = os.environ.get("SMTP_PASSWORD", "").strip()
        if not (recipient and smtp_user and smtp_pass):
            return {"sent": False, "reason": "smtp_unconfigured"}

        smtp_host = os.environ.get("SMTP_HOST", "smtp.gmail.com").strip() or "smtp.gmail.com"
        try:
            smtp_port = int(os.environ.get("SMTP_PORT", "587").strip() or "587")
        except ValueError:
            smtp_port = 587
        smtp_from = os.environ.get("SMTP_FROM", "").strip() or f"AvGas Map <{smtp_user}>"

        clean_summary = re.sub(r"[\r\n]+", " ", str(summary or "Health Alert")).strip()[:160]
        clean_detail = str(detail or "").strip()[:1200]
        subject = f"[AvGas Map Alert] {clean_summary}"
        for hdr_val in (smtp_from, recipient, subject):
            if "\r" in str(hdr_val) or "\n" in str(hdr_val) or "\x00" in str(hdr_val):
                return {"sent": False, "reason": "invalid_header"}

        iso_now = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(ts_now))
        text_body = (
            f"AvGas Map Proactive Health Alert\n"
            f"Time: {iso_now}\n"
            f"Alert Type: {alert_kind}\n"
            f"Summary: {clean_summary}\n\n"
            f"{clean_detail}\n\n"
            "Alerts are throttled to at most once every 12 hours.\n"
        )
        html_body = f"""
        <div style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; max-width: 560px; margin: 0 auto; padding: 20px; background: #0f172a; color: #e2e8f0; border-radius: 12px; border: 1px solid #334155;">
          <div style="font-size: 16px; font-weight: 700; color: #f59e0b; margin-bottom: 10px;">⚠️ AvGas Map Health Alert</div>
          <div style="font-size: 14px; font-weight: 600; color: #f8fafc; margin-bottom: 8px;">{escape(clean_summary)}</div>
          <div style="font-size: 12px; color: #94a3b8; margin-bottom: 14px;">
            <strong>Time:</strong> {escape(iso_now)}<br>
            <strong>Type:</strong> {escape(alert_kind)}
          </div>
          <pre style="white-space: pre-wrap; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; background: #1e293b; color: #cbd5e1; padding: 12px; border-radius: 8px; border: 1px solid #334155;">{escape(clean_detail or clean_summary)}</pre>
          <p style="margin-top: 14px; font-size: 12px; color: #94a3b8;">
            Proactive health alerts are rate-limited with a 12-hour cooldown.
          </p>
        </div>
        """

        try:
            msg = EmailMessage(policy=email_policy.SMTP)
            msg["From"] = smtp_from
            msg["To"] = recipient
            msg["Subject"] = subject
            msg.set_content(text_body, subtype="plain", charset="utf-8")
            msg.add_alternative(html_body, subtype="html", charset="utf-8")

            try:
                from .airnav_client import _get_ssl_context
            except ImportError:
                try:
                    from airnav_client import _get_ssl_context
                except ImportError:
                    _get_ssl_context = None
            tls_ctx = _get_ssl_context(verify=True) if _get_ssl_context else ssl.create_default_context()
            with smtplib.SMTP(smtp_host, smtp_port, timeout=10) as server:
                server.starttls(context=tls_ctx)
                server.login(smtp_user, smtp_pass)
                server.send_message(msg)
        except Exception as exc:
            return {"sent": False, "reason": "smtp_error", "error": str(exc)}

        with self.guard._write_tx() as conn:
            self.guard._set_kv(conn, "warmer_last_alert_at", f"{ts_now:.3f}")
            self.guard._set_kv(conn, "warmer_last_alert_kind", str(alert_kind)[:64])
        return {"sent": True, "recipient": recipient, "kind": alert_kind}

    def _track_circuit_breaker_health(
        self,
        circuit_open: bool,
        reason: str = "",
        retry_after: int = 0,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Track continuous circuit-breaker open duration and alert admin once threshold is exceeded."""
        ts_now = time.time() if now is None else float(now)
        if not circuit_open:
            with self.guard._write_tx() as conn:
                if self.guard._get_kv(conn, "warmer_circuit_open_since", ""):
                    self.guard._set_kv(conn, "warmer_circuit_open_since", "")
            return {"open": False, "alerted": False}

        with self.guard._write_tx() as conn:
            existing = float(self.guard._get_kv(conn, "warmer_circuit_open_since", "0") or 0)
            if existing <= 0:
                self.guard._set_kv(conn, "warmer_circuit_open_since", f"{ts_now:.3f}")
                open_since = ts_now
            else:
                open_since = existing

        open_duration = max(0.0, ts_now - open_since)
        if open_duration >= self.circuit_alert_after_seconds:
            hrs = open_duration / 3600.0
            res = self._send_admin_health_alert(
                "circuit_breaker_open",
                f"Upstream fuel circuit breaker open for {hrs:.1f}h",
                detail=(
                    f"Reason: {reason or 'unknown'}\n"
                    f"Open duration: {int(open_duration)}s ({hrs:.2f} hours)\n"
                    f"Next retry in: {int(retry_after)}s\n"
                    "Check Admin Insights -> Dataset & Cache for details."
                ),
                now=ts_now,
            )
            return {"open": True, "open_duration": open_duration, "alerted": bool(res.get("sent")), "alert": res}
        return {"open": True, "open_duration": open_duration, "alerted": False}

    def maybe_prune_expired_pii(self, force: bool = False) -> Dict[str, Any]:
        """Periodically prune expired OTPs, FBO tokens, stale unverified users, and old auth events."""
        now_mono = time.monotonic()
        if (
            not force
            and self._last_pii_prune_mono is not None
            and (now_mono - self._last_pii_prune_mono) < self.pii_prune_interval_seconds
        ):
            return {"ran": False, "reason": "interval_not_elapsed"}
        db_path = getattr(self.guard, "db_path", None) or getattr(self.airnav, "db_path", None)
        if not db_path or not isinstance(db_path, (str, os.PathLike)):
            return {"ran": False, "reason": "no_db_path"}
        try:
            pruned = prune_expired_pii_and_tokens(os.fspath(db_path))
            self._last_pii_prune_mono = now_mono
            return {"ran": True, "pruned": pruned}
        except Exception as exc:
            return {"ran": False, "reason": "error", "error": str(exc)}

    def maybe_sync_canada_fuel_feed(self, force: bool = False) -> Dict[str, Any]:
        """
        Sync the polite daily Canadian 100ll.ca retail fuel feed (at most once per 24h)
        and invalidate the catalog summary cache when updated. Skipped under pytest unless mocked.
        """
        in_pytest = bool(os.environ.get("PYTEST_CURRENT_TEST"))
        if in_pytest and sync_canada_fuel_feed is _DEFAULT_SYNC_CA_FUEL_FEED:
            return {"synced": False, "reason": "pytest_skipped"}

        now = time.time()
        if not force:
            conn = self.guard._connect()
            try:
                last_check = float(self.guard._get_kv(conn, "ca_fuel_last_check_at", "0") or 0)
            finally:
                conn.close()
            if last_check > 0 and (now - last_check) < CA_FUEL_SYNC_INTERVAL_SECONDS:
                return {"synced": False, "reason": "interval_not_elapsed"}
            try:
                if not CanadaFuelStore(self.db_path).is_sync_due(now_ts=now):
                    return {"synced": False, "reason": "not_due"}
            except Exception:
                pass

        with self.guard.singleflight("ca_fuel:sync", ttl=120.0, wait_timeout=0.1) as (is_leader, _waited):
            if not is_leader:
                return {"synced": False, "reason": "lock_held"}
            try:
                res = sync_canada_fuel_feed(
                    self.db_path,
                    force=force,
                    allow_network=True,
                )
                synced = bool((res or {}).get("synced"))
                status_str = (
                    f"synced ({res.get('active_airports', 0)} active / {res.get('total_airports', 0)} total)"
                    if synced
                    else f"skipped ({(res or {}).get('reason', 'not_due')})"
                )
                with self.guard._write_tx() as conn:
                    self.guard._set_kv(conn, "ca_fuel_last_check_at", f"{time.time():.3f}")
                    self.guard._set_kv(conn, "ca_fuel_last_status", status_str[:120])

                if synced:
                    core = self._get_catalog_helpers()
                    if hasattr(core, "invalidate_summary_cache"):
                        core.invalidate_summary_cache(directory=self.data_dir, force_catalog_reload=True)
                    else:
                        core.load_catalog(directory=self.data_dir, force_reload=True)
                        core.get_summary_catalog_bytes(directory=self.data_dir, force_reload=True)
                return res
            except Exception as exc:
                try:
                    with self.guard._write_tx() as conn:
                        self.guard._set_kv(conn, "ca_fuel_last_check_at", f"{time.time():.3f}")
                        self.guard._set_kv(conn, "ca_fuel_last_status", f"error ({str(exc)[:80]})")
                except Exception:
                    pass
                return {"synced": False, "reason": "error", "error": str(exc)}

    def maybe_sync_canada_airspace(self, force: bool = False) -> Dict[str, Any]:
        """
        Sync Canadian Class F Special Use Airspace (CYR/CYA/CYD) on the 56-day
        NAV CANADA AIRAC cadence. Skipped under pytest unless monkeypatched.
        """
        in_pytest = bool(os.environ.get("PYTEST_CURRENT_TEST"))
        if in_pytest and sync_canada_airspace is _DEFAULT_SYNC_CA_AIRSPACE:
            return {"updated": False, "reason": "pytest_skipped"}

        now = time.time()
        if not force:
            conn = self.guard._connect()
            try:
                last_check = float(self.guard._get_kv(conn, "ca_airspace_last_check_at", "0") or 0)
            finally:
                conn.close()
            if last_check > 0 and (now - last_check) < CA_AIRSPACE_SYNC_INTERVAL_SECONDS:
                return {"updated": False, "reason": "interval_not_elapsed"}

        with self.guard.singleflight("ca_airspace:sync", ttl=180.0, wait_timeout=0.1) as (is_leader, _waited):
            if not is_leader:
                return {"updated": False, "reason": "lock_held"}
            try:
                res = sync_canada_airspace(
                    directory=self.data_dir,
                    force=force,
                    allow_network=True,
                )
                updated = bool((res or {}).get("updated"))
                cnt = int((res or {}).get("count") or 0)
                status_str = (
                    f"updated ({cnt} Class F)"
                    if updated
                    else f"current ({cnt} Class F)"
                )
                with self.guard._write_tx() as conn:
                    self.guard._set_kv(conn, "ca_airspace_last_check_at", f"{time.time():.3f}")
                    self.guard._set_kv(conn, "ca_airspace_last_status", status_str[:120])
                if updated:
                    clear_sua_cache()
                return res or {"updated": False}
            except Exception as exc:
                try:
                    with self.guard._write_tx() as conn:
                        self.guard._set_kv(conn, "ca_airspace_last_check_at", f"{time.time():.3f}")
                        self.guard._set_kv(conn, "ca_airspace_last_status", f"error ({str(exc)[:80]})")
                except Exception:
                    pass
                return {"updated": False, "reason": "error", "error": str(exc)}

    def maybe_sync_customs_aoe(self, force: bool = False) -> Dict[str, Any]:
        """
        Sync official CBSA + US CBP Customs Airport of Entry (AOE) designations
        every 30 days. Safe when aerofuel.customs_aoe is absent; skipped under pytest.
        """
        if os.environ.get("PYTEST_CURRENT_TEST"):
            return {"updated": False, "reason": "pytest_skipped"}

        try:
            from .customs_aoe import (
                CUSTOMS_AOE_SYNC_INTERVAL_SECONDS as _AOE_INTERVAL,
                sync_customs_aoe,
            )
        except ImportError:
            try:
                from customs_aoe import (
                    CUSTOMS_AOE_SYNC_INTERVAL_SECONDS as _AOE_INTERVAL,
                    sync_customs_aoe,
                )
            except ImportError:
                return {"updated": False, "reason": "module_unavailable"}

        interval = int(_AOE_INTERVAL or CUSTOMS_AOE_SYNC_INTERVAL_SECONDS)
        now = time.time()
        if not force:
            conn = self.guard._connect()
            try:
                last_check = float(self.guard._get_kv(conn, "customs_aoe_last_check_at", "0") or 0)
            finally:
                conn.close()
            if last_check > 0 and (now - last_check) < interval:
                return {"updated": False, "reason": "interval_not_elapsed"}

        with self.guard.singleflight("customs_aoe:sync", ttl=180.0, wait_timeout=0.1) as (is_leader, _waited):
            if not is_leader:
                return {"updated": False, "reason": "lock_held"}
            try:
                res = sync_customs_aoe(
                    directory=self.data_dir,
                    force=force,
                    allow_network=True,
                )
                updated = bool((res or {}).get("updated") or (res or {}).get("synced"))
                cnt = int((res or {}).get("count") or (res or {}).get("total") or 0)
                status_str = f"updated ({cnt} AOEs)" if updated else f"current ({cnt} AOEs)"
                with self.guard._write_tx() as conn:
                    self.guard._set_kv(conn, "customs_aoe_last_check_at", f"{time.time():.3f}")
                    self.guard._set_kv(conn, "customs_aoe_last_status", status_str[:120])
                if updated:
                    core = self._get_catalog_helpers()
                    if hasattr(core, "invalidate_summary_cache"):
                        core.invalidate_summary_cache(directory=self.data_dir, force_catalog_reload=True)
                    else:
                        core.load_catalog(directory=self.data_dir, force_reload=True)
                        core.get_summary_catalog_bytes(directory=self.data_dir, force_reload=True)
                return res or {"updated": False}
            except Exception as exc:
                try:
                    with self.guard._write_tx() as conn:
                        self.guard._set_kv(conn, "customs_aoe_last_check_at", f"{time.time():.3f}")
                        self.guard._set_kv(conn, "customs_aoe_last_status", f"error ({str(exc)[:80]})")
                except Exception:
                    pass
                return {"updated": False, "reason": "error", "error": str(exc)}

    def run_once(self, force: bool = False) -> Dict[str, Any]:
        """Execute at most one regional AirNav cache warm if interval and budget allow."""
        self.maybe_prune_expired_pii(force=False)
        self.maybe_sync_canada_fuel_feed(force=False)
        self.maybe_sync_canada_airspace(force=False)
        self.maybe_sync_customs_aoe(force=False)
        if not force and not self.enabled:
            return {"ran": False, "reason": "disabled"}

        now = time.time()
        if not force:
            conn = self.guard._connect()
            try:
                last_run = float(self.guard._get_kv(conn, "warmer_last_run_at", "0") or 0)
                next_run = float(self.guard._get_kv(conn, "warmer_next_run_at", "0") or 0)
            finally:
                conn.close()
            if next_run > 0:
                if now < next_run:
                    return {"ran": False, "reason": "interval_not_elapsed"}
            elif (now - last_run) < self.interval_seconds:
                return {"ran": False, "reason": "interval_not_elapsed"}

        with self.guard.singleflight("warmer:tick", ttl=60.0, wait_timeout=0.5) as (is_leader, _waited):
            if not is_leader:
                return {"ran": False, "reason": "lock_held"}

            circuit_open, retry_after, reason = self.guard.check_circuit()
            self._track_circuit_breaker_health(circuit_open, reason=reason, retry_after=retry_after)
            if circuit_open:
                self._set_warmer_status(f"skipped_circuit_open ({reason})")
                return {"ran": False, "reason": "circuit_open", "retry_after": retry_after}

            metrics = self.guard.get_metrics()
            budget_cap = int(self.guard.global_max_per_hour * 0.7)
            if self.guard.global_max_per_hour > 0 and metrics["outbound_1h"] >= max(1, budget_cap):
                self._set_warmer_status("skipped_budget_headroom")
                return {"ran": False, "reason": "budget_headroom"}

            target_icao, tier = self.pick_next_target()
            if not target_icao:
                self._set_warmer_status("all_fresh")
                return {"ran": False, "reason": "all_fresh"}

            if tier == "fbo_contact_backfill":
                return self._backfill_fbo_contacts(target_icao, update_schedule=True)

            return self._warm_target(target_icao, tier=tier, update_schedule=True)

    def run_demand_drain_once(self) -> Dict[str, Any]:
        """Drain at most one stale demand-queued airport if budget, pacing, and cooldown allow."""
        if not self.enabled:
            return {"ran": False, "reason": "disabled"}

        now = time.time()
        conn = self.guard._connect()
        try:
            last_drain = float(self.guard._get_kv(conn, "warmer_last_demand_drain_at", "0") or 0)
            next_allowed = float(self.guard._get_kv(conn, "next_allowed_at", "0") or 0)
        finally:
            conn.close()

        if self.demand_drain_cooldown_seconds > 0 and (now - last_drain) < self.demand_drain_cooldown_seconds:
            return {"ran": False, "reason": "cooldown_not_elapsed"}

        with self.guard.singleflight("warmer:demand_drain", ttl=60.0, wait_timeout=0.1) as (is_leader, _waited):
            if not is_leader:
                return {"ran": False, "reason": "lock_held"}

            circuit_open, retry_after, _reason = self.guard.check_circuit()
            if circuit_open:
                return {"ran": False, "reason": "circuit_open", "retry_after": retry_after}

            metrics = self.guard.get_metrics()
            if self.guard.global_max_per_hour > 0:
                hr_cap = max(1, int(self.guard.global_max_per_hour * 0.7))
                if (metrics["outbound_1h"] + metrics.get("inflight_reservations", 0)) >= hr_cap:
                    return {"ran": False, "reason": "budget_headroom"}

            if self.guard.global_max_per_minute > 0:
                min_cap = max(1, int(self.guard.global_max_per_minute * 0.6))
                if (metrics["outbound_1m"] + metrics.get("inflight_reservations", 0)) >= min_cap:
                    return {"ran": False, "reason": "minute_headroom"}

            if self.guard.max_queue_wait >= 0 and max(0.0, next_allowed - time.time()) > self.guard.max_queue_wait:
                return {"ran": False, "reason": "queue_busy"}

            target_icao = self._pick_next_demand_target()
            if not target_icao:
                return {"ran": False, "reason": "queue_empty"}

            with self.guard._write_tx() as conn:
                self.guard._set_kv(conn, "warmer_last_demand_drain_at", f"{time.time():.3f}")

            return self._warm_target(target_icao, tier="demand_drain", update_schedule=False)

    def trigger_demand_drain(self) -> bool:
        """Spawn a lightweight non-blocking background pass to drain demand-queued airports."""
        if not self.enabled or os.environ.get("PYTEST_CURRENT_TEST"):
            return False
        with self._drain_lock:
            if self._drain_running:
                return False
            self._drain_running = True

        def _worker():
            try:
                self.run_demand_drain_once()
            except Exception:
                pass
            finally:
                with self._drain_lock:
                    self._drain_running = False

        threading.Thread(target=_worker, name="airnav-demand-drain", daemon=True).start()
        return True

    def maybe_refresh_faa_nasr(self, force: bool = False) -> Dict[str, Any]:
        """Periodically verify and sync active FAA 28-day NASR data (coordinated across workers)."""
        if not force and not DEFAULT_FAA_NASR_AUTO_SYNC:
            return {"checked": False, "updated": False, "reason": "disabled"}

        now = time.time()
        if not force:
            conn = self.guard._connect()
            try:
                last_check = float(self.guard._get_kv(conn, "faa_nasr_last_check_at", "0") or 0)
            finally:
                conn.close()
            if last_check > 0 and (now - last_check) < self.faa_nasr_check_interval_seconds:
                return {"checked": False, "updated": False, "reason": "interval_not_elapsed"}

        with self.guard.singleflight("faa_nasr:check", ttl=300.0, wait_timeout=0.1) as (is_leader, _waited):
            if not is_leader:
                return {"checked": False, "updated": False, "reason": "lock_held"}
            try:
                res = refresh_faa_nasr_if_due(
                    self.data_dir,
                    check_interval_seconds=self.faa_nasr_check_interval_seconds,
                    force=force,
                )
                if res.get("updated"):
                    core = self._get_catalog_helpers()
                    core.load_catalog(directory=self.data_dir, force_reload=True)
                    core.get_summary_catalog_bytes(directory=self.data_dir, force_reload=True)
                    self._grid_cells = None
                    self._grid_centers = None
                    self._grid_sig = None

                eff = res.get("effective_date") or "unknown"
                status_str = f"updated ({eff})" if res.get("updated") else f"current ({eff})"
                with self.guard._write_tx() as conn:
                    self.guard._set_kv(conn, "faa_nasr_last_check_at", f"{time.time():.3f}")
                    self.guard._set_kv(conn, "faa_nasr_last_status", status_str[:120])
                    self.guard._set_kv(conn, "faa_nasr_consecutive_failures", "0")

                # Non-fatal 28-day FAA SUA polygon sync alongside NASR freshness check.
                # Skips live network calls under pytest unless sync_faa_sua_data is monkeypatched.
                try:
                    in_pytest = bool(os.environ.get("PYTEST_CURRENT_TEST"))
                    sua_is_mocked = sync_faa_sua_data is not _DEFAULT_SYNC_FAA_SUA_DATA
                    if not in_pytest or sua_is_mocked:
                        sua_res = sync_faa_sua_data(
                            data_dir=self.data_dir,
                            force=bool(force or res.get("updated")),
                        )
                        sua_cnt = int((sua_res or {}).get("count") or 0)
                        sua_eff = (sua_res or {}).get("effective_date") or eff
                        sua_status = (
                            f"updated ({sua_eff}, {sua_cnt} SUAs)"
                            if (sua_res or {}).get("updated")
                            else f"current ({sua_eff}, {sua_cnt} SUAs)"
                        )
                        with self.guard._write_tx() as conn:
                            self.guard._set_kv(conn, "faa_sua_last_check_at", f"{time.time():.3f}")
                            self.guard._set_kv(conn, "faa_sua_last_status", sua_status[:120])
                except Exception as sua_exc:
                    try:
                        with self.guard._write_tx() as conn:
                            self.guard._set_kv(conn, "faa_sua_last_check_at", f"{time.time():.3f}")
                            self.guard._set_kv(conn, "faa_sua_last_status", f"error ({str(sua_exc)[:80]})")
                    except Exception:
                        pass

                return res
            except Exception as exc:
                with self.guard._write_tx() as conn:
                    self.guard._set_kv(conn, "faa_nasr_last_check_at", f"{time.time():.3f}")
                    self.guard._set_kv(conn, "faa_nasr_last_status", f"error ({str(exc)[:80]})")
                    fail_count = self.guard._inc_kv(conn, "faa_nasr_consecutive_failures", 1)
                if fail_count >= self.nasr_alert_failure_threshold:
                    self._send_admin_health_alert(
                        "faa_nasr_sync_failed",
                        f"FAA 28-day NASR sync failed {fail_count} consecutive times",
                        detail=f"Last error: {exc}",
                    )
                return {"checked": True, "updated": False, "reason": "error", "error": str(exc)}

    def record_worker_heartbeat(self, mode: str = "in_process", now: Optional[float] = None) -> None:
        """Persist a lightweight warmer worker liveness heartbeat in SQLite kv_state."""
        ts_now = time.time() if now is None else float(now)
        try:
            with self.guard._write_tx() as conn:
                self.guard._set_kv(conn, "warmer_worker_heartbeat_at", f"{ts_now:.3f}")
                self.guard._set_kv(conn, "warmer_worker_mode", str(mode or "in_process")[:32])
        except Exception:
            pass

    def _worker_loop(self, mode: str = "in_process", skip_initial_delay: bool = False) -> None:
        self.record_worker_heartbeat(mode=mode)
        if not skip_initial_delay:
            # Initial randomized delay so startup traffic & readiness probes complete cleanly first
            initial_delay = random.uniform(45.0, 120.0) if self.jitter_ratio > 0 else 60.0
            if self._stop_event.wait(initial_delay):
                return
        wake_base = min(60.0, float(self.interval_seconds))
        while not self._stop_event.is_set():
            self.record_worker_heartbeat(mode=mode)
            try:
                self.maybe_prune_expired_pii(force=False)
            except Exception:
                pass
            try:
                self.maybe_refresh_faa_nasr(force=False)
            except Exception:
                pass
            try:
                self.maybe_sync_canada_fuel_feed(force=False)
            except Exception:
                pass
            try:
                self.maybe_sync_canada_airspace(force=False)
            except Exception:
                pass
            try:
                self.maybe_sync_customs_aoe(force=False)
            except Exception:
                pass
            try:
                self.run_once(force=False)
            except Exception:
                pass
            wait_secs = random.uniform(max(5.0, wake_base * 0.5), wake_base) if self.jitter_ratio > 0 else wake_base
            if self._stop_event.wait(wait_secs):
                break

    def run_forever(self, skip_initial_delay: bool = False) -> None:
        """Run the background warmer loop in the foreground (used by the dedicated avgas-warmer worker)."""
        self._stop_event.clear()
        self._worker_loop(mode="dedicated_worker", skip_initial_delay=skip_initial_delay)

    def start(self) -> bool:
        """Start the background warmer daemon thread if enabled."""
        if not self.enabled or os.environ.get("PYTEST_CURRENT_TEST"):
            return False
        if self._thread is not None and self._thread.is_alive():
            return False
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._worker_loop, name="airnav-cache-warmer", daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def get_status(self) -> Dict[str, Any]:
        conn = self.guard._connect()
        try:
            queue_depth = conn.execute("SELECT COUNT(*) FROM warmer_queue").fetchone()[0]
            try:
                flagged_count = conn.execute("SELECT COUNT(*) FROM warmer_no_fuel_flags").fetchone()[0]
            except Exception:
                flagged_count = 0
            kv = dict(conn.execute("SELECT key, value FROM kv_state WHERE key LIKE 'warmer_%'").fetchall())
            nasr_kv = dict(conn.execute("SELECT key, value FROM kv_state WHERE key LIKE 'faa_nasr_%'").fetchall())
            sua_kv = dict(conn.execute("SELECT key, value FROM kv_state WHERE key LIKE 'faa_sua_%'").fetchall())
            ca_fuel_kv = dict(conn.execute("SELECT key, value FROM kv_state WHERE key LIKE 'ca_fuel_%'").fetchall())
            ca_air_kv = dict(conn.execute("SELECT key, value FROM kv_state WHERE key LIKE 'ca_airspace_%'").fetchall())
            aoe_kv = dict(conn.execute("SELECT key, value FROM kv_state WHERE key LIKE 'customs_aoe_%'").fetchall())
        finally:
            conn.close()

        last_run_ts = float(kv.get("warmer_last_run_at", "0") or 0)
        last_run_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(last_run_ts)) if last_run_ts > 0 else None
        next_run_ts = float(kv.get("warmer_next_run_at", "0") or 0)
        next_run_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(next_run_ts)) if next_run_ts > 0 else None
        circuit_open_since_ts = float(kv.get("warmer_circuit_open_since", "0") or 0)
        circuit_open_since = (
            time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(circuit_open_since_ts))
            if circuit_open_since_ts > 0
            else None
        )
        last_alert_ts = float(kv.get("warmer_last_alert_at", "0") or 0)
        last_alert_at = (
            time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(last_alert_ts))
            if last_alert_ts > 0
            else None
        )
        hb_ts = float(kv.get("warmer_worker_heartbeat_at", "0") or 0)
        hb_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(hb_ts)) if hb_ts > 0 else None
        in_process_running = bool(self._thread is not None and self._thread.is_alive())
        external_worker_alive = hb_ts > 0 and (time.time() - hb_ts) < 180.0
        is_running = in_process_running or external_worker_alive
        if in_process_running:
            worker_mode = "in_process"
        elif external_worker_alive:
            worker_mode = kv.get("warmer_worker_mode") or "dedicated_worker"
        else:
            worker_mode = "stopped"

        nasr_meta = get_local_nasr_meta(self.data_dir)
        nasr_check_ts = float(nasr_kv.get("faa_nasr_last_check_at", "0") or nasr_meta.get("last_checked_at") or 0)
        nasr_check_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(nasr_check_ts)) if nasr_check_ts > 0 else None
        sua_meta = get_local_sua_meta(self.data_dir)
        sua_check_ts = float(sua_kv.get("faa_sua_last_check_at", "0") or 0)
        sua_check_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(sua_check_ts)) if sua_check_ts > 0 else None
        ca_sync_ts = 0.0
        try:
            ca_sync_ts = CanadaFuelStore(self.db_path).get_last_sync_ts()
        except Exception:
            ca_sync_ts = 0.0
        ca_check_ts = float(ca_fuel_kv.get("ca_fuel_last_check_at", "0") or ca_sync_ts or 0)
        ca_check_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ca_check_ts)) if ca_check_ts > 0 else None

        hubs_count = len(self._grid_cells) if self._grid_cells is not None else 0
        unsearched_faa_fuel = 0
        unsearched_faa_no_fuel = 0
        faa_no_fuel_preempted = 0
        try:
            core = self._get_catalog_helpers()
            catalog = core.load_catalog(directory=self.data_dir, force_reload=False) or {}
            airports = catalog.get("airports", [])
            if hubs_count == 0:
                hubs_count = len(self._build_grid_cells(airports))
            cache_idx = self._load_cache_freshness_index()
            flagged_set = self.get_flagged_no_fuel_icaos()
            b_faa, b_civ, b_mil = self._collect_unsearched_buckets(airports, cache_idx, flagged_set)
            unsearched_faa_fuel = len(b_faa)
            unsearched_faa_no_fuel = len(b_civ) + len(b_mil)
            for apt in airports:
                if not self._is_us_airport(apt):
                    continue
                if apt.get("faa_reports_fuel") or apt.get("fbos") or apt.get("best_price") is not None:
                    continue
                icao_a = (apt.get("icao") or "").upper().strip()
                if not icao_a or apt.get("lat") is None or apt.get("lon") is None:
                    continue
                faa_a = (apt.get("faa") or "").upper().strip()
                keys = set(self._ident_aliases(icao_a))
                if faa_a:
                    keys.update(self._ident_aliases(faa_a))
                if not any(k in flagged_set or k in cache_idx for k in keys):
                    faa_no_fuel_preempted += 1
        except Exception:
            pass
        unsearched_remaining = unsearched_faa_fuel + unsearched_faa_no_fuel
        backfill_stats = {"airports_needing_backfill": 0, "airports_checked": 0}
        try:
            fbo_dir = self._get_fbo_directory()
            if fbo_dir is not None:
                backfill_stats = fbo_dir.get_contact_backfill_stats()
        except Exception:
            pass

        return {
            "enabled": bool(self.enabled or external_worker_alive),
            "running": is_running,
            "mode": worker_mode,
            "worker_heartbeat_at": hb_at,
            "interval_seconds": self.interval_seconds,
            "jitter_ratio": self.jitter_ratio,
            "stale_threshold_seconds": self.stale_threshold_seconds,
            "unsearched_every_n": self.unsearched_every_n,
            "fbo_backfill_every_n": self.fbo_backfill_every_n,
            "private_fuel_every_n": self.private_fuel_every_n,
            "queue_depth": int(queue_depth),
            "flagged_no_fuel_count": int(flagged_count),
            "unsearched_remaining": int(unsearched_remaining),
            "unsearched_faa_fuel": int(unsearched_faa_fuel),
            "unsearched_faa_no_fuel": int(unsearched_faa_no_fuel),
            "faa_no_fuel_preempted": int(faa_no_fuel_preempted),
            "unsearched_checked_total": int(kv.get("warmer_unsearched_checked", "0") or 0),
            "unsearched_confirmed_no_fuel_total": int(kv.get("warmer_unsearched_no_fuel", "0") or 0),
            "unsearched_found_fuel_total": int(kv.get("warmer_unsearched_found_fuel", "0") or 0),
            "fbo_backfill_remaining": int(backfill_stats.get("airports_needing_backfill", 0)),
            "fbo_backfill_airports_checked": int(backfill_stats.get("airports_checked", 0)),
            "fbo_backfill_checked_total": int(kv.get("warmer_fbo_backfill_checked", "0") or 0),
            "fbo_backfill_enriched_total": int(kv.get("warmer_fbo_backfill_enriched", "0") or 0),
            "grid_cells_count": int(hubs_count),
            "grid_hubs_count": int(hubs_count),
            "runs_total": int(kv.get("warmer_runs", "0") or 0),
            "airports_refreshed_total": int(kv.get("warmer_airports_refreshed", "0") or 0),
            "last_icao": kv.get("warmer_last_icao") or None,
            "last_run_at": last_run_at,
            "next_run_at": next_run_at,
            "last_status": kv.get("warmer_last_status") or "idle",
            "circuit_open_since": circuit_open_since,
            "last_alert_at": last_alert_at,
            "last_alert_kind": kv.get("warmer_last_alert_kind") or None,
            "faa_nasr": {
                "auto_sync": DEFAULT_FAA_NASR_AUTO_SYNC,
                "check_interval_seconds": self.faa_nasr_check_interval_seconds,
                "effective_date": nasr_meta.get("effective_date"),
                "synced_at_human": nasr_meta.get("synced_at_human"),
                "last_check_at": nasr_check_at,
                "last_status": nasr_kv.get("faa_nasr_last_status") or ("current" if nasr_meta.get("effective_date") else "idle"),
            },
            "faa_sua": {
                "auto_sync": DEFAULT_FAA_NASR_AUTO_SYNC,
                "effective_date": sua_meta.get("effective_date"),
                "fetched_at": sua_meta.get("fetched_at"),
                "us_count": sua_meta.get("us_count", 0),
                "ca_count": sua_meta.get("ca_count", 0),
                "count": sua_meta.get("count", 0),
                "last_check_at": sua_check_at,
                "last_status": sua_kv.get("faa_sua_last_status") or ("current" if sua_meta.get("count") else "idle"),
            },
            "canada_airspace": {
                "sync_interval_seconds": CA_AIRSPACE_SYNC_INTERVAL_SECONDS,
                "count": sua_meta.get("ca_count", 0),
                "generated_at": sua_meta.get("ca_generated_at"),
                "last_check_at": (
                    time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(ca_air_kv.get("ca_airspace_last_check_at", "0") or 0)))
                    if float(ca_air_kv.get("ca_airspace_last_check_at", "0") or 0) > 0
                    else None
                ),
                "last_status": ca_air_kv.get("ca_airspace_last_status") or ("current" if sua_meta.get("ca_count") else "idle"),
            },
            "customs_aoe": {
                "sync_interval_seconds": CUSTOMS_AOE_SYNC_INTERVAL_SECONDS,
                "last_check_at": (
                    time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(aoe_kv.get("customs_aoe_last_check_at", "0") or 0)))
                    if float(aoe_kv.get("customs_aoe_last_check_at", "0") or 0) > 0
                    else None
                ),
                "last_status": aoe_kv.get("customs_aoe_last_status") or "idle",
            },
            "canada_fuel": {
                "sync_interval_seconds": CA_FUEL_SYNC_INTERVAL_SECONDS,
                "airnav_hub_allowlist": sorted(CA_AIRNAV_HUB_ALLOWLIST),
                "last_sync_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ca_sync_ts)) if ca_sync_ts > 0 else None,
                "last_check_at": ca_check_at,
                "last_status": ca_fuel_kv.get("ca_fuel_last_status") or ("current" if ca_sync_ts > 0 else "idle"),
            },
        }
