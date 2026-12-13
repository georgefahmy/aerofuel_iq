#!/usr/bin/env python3
"""
cache_warmer.py
Gentle, cross-worker-coordinated background cache warmer for AeroFuel IQ.
Uses AirNav's regional local.html query (~20-40 airports per call) on a slow
interval to keep home airports, demand-queued airports, and a nationwide spatial
grid fresh without triggering live AirNav spikes from public visitors.
"""

from __future__ import annotations

import math
import os
import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_WARMER_ENABLED = os.environ.get("AIRNAV_WARMER_ENABLED", "1").lower() not in ("0", "false", "no")
DEFAULT_WARMER_INTERVAL_SECONDS = int(os.environ.get("AIRNAV_WARMER_INTERVAL_SECONDS", "900"))  # 15 min
DEFAULT_WARMER_STALE_THRESHOLD_SECONDS = int(os.environ.get("AIRNAV_WARMER_STALE_THRESHOLD_SECONDS", "216000"))  # 60h
DEFAULT_WARMER_GRID_RADIUS_MILES = float(os.environ.get("AIRNAV_WARMER_GRID_RADIUS_MILES", "55.0"))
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
    ):
        self.airnav = airnav_client
        self.guard = airnav_client.guard
        self.data_dir = data_dir
        self.enabled = DEFAULT_WARMER_ENABLED if enabled is None else bool(enabled)
        self.interval_seconds = (
            DEFAULT_WARMER_INTERVAL_SECONDS if interval_seconds is None else max(5, int(interval_seconds))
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

        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._grid_centers: Optional[List[str]] = None
        self._init_queue_table()

    def _init_queue_table(self) -> None:
        with self.guard._write_tx() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS warmer_queue ("
                "icao TEXT PRIMARY KEY, "
                "queued_at REAL NOT NULL, "
                "hits INTEGER NOT NULL DEFAULT 1)"
            )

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

    def _build_grid_centers(self, airports: List[Dict[str, Any]]) -> List[str]:
        """Deterministic greedy spatial cover over priced/cached US public airports."""
        if self._grid_centers is not None:
            return self._grid_centers

        candidates = []
        fallback_all = []
        for apt in airports:
            icao = (apt.get("icao") or "").upper().strip()
            lat, lon = apt.get("lat"), apt.get("lon")
            if not icao or lat is None or lon is None:
                continue
            item = (icao, float(lat), float(lon))
            fallback_all.append(item)
            has_fuel = bool(apt.get("fbos")) or (apt.get("best_price") is not None)
            if has_fuel:
                candidates.append(item)

        if not candidates:
            candidates = fallback_all

        candidates.sort(key=lambda item: item[0])
        selected: List[Tuple[str, float, float]] = []
        radius = self.grid_radius_miles

        for icao, lat, lon in candidates:
            covered = False
            for _s_icao, s_lat, s_lon in selected:
                if _haversine_miles(lat, lon, s_lat, s_lon) <= radius:
                    covered = True
                    break
            if not covered:
                selected.append((icao, lat, lon))

        if selected:
            self._grid_centers = [s[0] for s in selected]
            return self._grid_centers
        return []

    def _is_stale_or_missing(self, icao: str) -> Tuple[bool, float]:
        entry = self.airnav.get_cache_entry(icao)
        if not entry:
            return True, float("inf")
        age = float(entry["age_seconds"])
        return age >= self.stale_threshold_seconds, age

    def pick_next_target(self) -> Tuple[Optional[str], str]:
        """
        Choose the next airport to refresh regionally:
          Tier 1: Oldest stale item in demand queue
          Tier 2: First stale home airport
          Tier 3: Oldest stale hub in nationwide spatial grid
        """
        # Tier 1: Demand queue
        conn = self.guard._connect()
        try:
            queued_rows = conn.execute(
                "SELECT icao FROM warmer_queue ORDER BY queued_at ASC, hits DESC"
            ).fetchall()
        finally:
            conn.close()

        fresh_to_prune = []
        for (q_icao,) in queued_rows:
            is_stale, _age = self._is_stale_or_missing(q_icao)
            if is_stale:
                if fresh_to_prune:
                    self._remove_from_queue(fresh_to_prune)
                return q_icao, "demand_queue"
            fresh_to_prune.append(q_icao)
        if fresh_to_prune:
            self._remove_from_queue(fresh_to_prune)

        # Tier 2: Home-region priority airports
        for h_icao in self.home_airports:
            is_stale, _age = self._is_stale_or_missing(h_icao)
            if is_stale:
                return h_icao, "home_region"

        # Tier 3: Nationwide grid hubs
        core = self._get_catalog_helpers()
        catalog = core.load_catalog(directory=self.data_dir, force_reload=False) or {}
        hubs = self._build_grid_centers(catalog.get("airports", []))
        oldest_icao = None
        oldest_age = -1.0
        for hub in hubs:
            is_stale, age = self._is_stale_or_missing(hub)
            if is_stale and age > oldest_age:
                oldest_age = age
                oldest_icao = hub
        if oldest_icao:
            return oldest_icao, "nationwide_grid"

        return None, "all_fresh"

    def _set_warmer_status(self, status: str, target_icao: Optional[str] = None, refreshed_count: int = 0) -> None:
        now = time.time()
        with self.guard._write_tx() as conn:
            self.guard._set_kv(conn, "warmer_last_run_at", f"{now:.3f}")
            self.guard._set_kv(conn, "warmer_last_status", status[:120])
            if target_icao:
                self.guard._set_kv(conn, "warmer_last_icao", target_icao)
            if refreshed_count > 0:
                self.guard._inc_kv(conn, "warmer_runs", 1)
                self.guard._inc_kv(conn, "warmer_airports_refreshed", refreshed_count)

    def run_once(self, force: bool = False) -> Dict[str, Any]:
        """Execute at most one regional AirNav cache warm if interval and budget allow."""
        if not force and not self.enabled:
            return {"ran": False, "reason": "disabled"}

        now = time.time()
        if not force:
            conn = self.guard._connect()
            try:
                last_run = float(self.guard._get_kv(conn, "warmer_last_run_at", "0") or 0)
            finally:
                conn.close()
            if (now - last_run) < self.interval_seconds:
                return {"ran": False, "reason": "interval_not_elapsed"}

        with self.guard.singleflight("warmer:tick", ttl=60.0, wait_timeout=0.5) as (is_leader, _waited):
            if not is_leader:
                return {"ran": False, "reason": "lock_held"}

            circuit_open, retry_after, reason = self.guard.check_circuit()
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

            core = self._get_catalog_helpers()
            try:
                local_res = self.airnav.fetch_local_fuel_prices(target_icao, force_refresh=True, use_cache=True)
                airports_list = (local_res or {}).get("airports") or []
                filtered = [
                    a
                    for a in airports_list
                    if core.find_catalog_airport(a.get("icao") or a.get("faa") or "", directory=self.data_dir) is not None
                    or (a.get("icao") or "").upper() == target_icao
                ]
                updated_icaos = []
                if filtered and not (local_res or {}).get("stale_fallback"):
                    updated_icaos = core.update_stored_fuel_data(filtered, directory=self.data_dir)

                refreshed = sorted(set([target_icao] + [c for c in updated_icaos if c]))
                self._remove_from_queue(refreshed)
                self._set_warmer_status(f"ok ({tier}: {len(updated_icaos)} updated)", target_icao=target_icao, refreshed_count=max(1, len(updated_icaos)))
                return {
                    "ran": True,
                    "tier": tier,
                    "target_icao": target_icao,
                    "updated_count": len(updated_icaos),
                    "updated_icaos": updated_icaos,
                }
            except Exception as exc:
                self._set_warmer_status(f"error ({str(exc)[:80]})", target_icao=target_icao)
                return {
                    "ran": False,
                    "tier": tier,
                    "target_icao": target_icao,
                    "reason": "error",
                    "error": str(exc),
                }

    def _worker_loop(self) -> None:
        # Initial delay so startup traffic & readiness probes complete cleanly first
        if self._stop_event.wait(60.0):
            return
        wake_step = min(60.0, float(self.interval_seconds))
        while not self._stop_event.is_set():
            try:
                self.run_once(force=False)
            except Exception:
                pass
            if self._stop_event.wait(wake_step):
                break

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
            kv = dict(conn.execute("SELECT key, value FROM kv_state WHERE key LIKE 'warmer_%'").fetchall())
        finally:
            conn.close()

        last_run_ts = float(kv.get("warmer_last_run_at", "0") or 0)
        last_run_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(last_run_ts)) if last_run_ts > 0 else None

        hubs_count = len(self._grid_centers) if self._grid_centers is not None else 0
        if hubs_count == 0:
            try:
                core = self._get_catalog_helpers()
                catalog = core.load_catalog(directory=self.data_dir, force_reload=False) or {}
                hubs_count = len(self._build_grid_centers(catalog.get("airports", [])))
            except Exception:
                hubs_count = 0

        return {
            "enabled": self.enabled,
            "running": bool(self._thread is not None and self._thread.is_alive()),
            "interval_seconds": self.interval_seconds,
            "stale_threshold_seconds": self.stale_threshold_seconds,
            "queue_depth": int(queue_depth),
            "grid_hubs_count": int(hubs_count),
            "runs_total": int(kv.get("warmer_runs", "0") or 0),
            "airports_refreshed_total": int(kv.get("warmer_airports_refreshed", "0") or 0),
            "last_icao": kv.get("warmer_last_icao") or None,
            "last_run_at": last_run_at,
            "last_status": kv.get("warmer_last_status") or "idle",
        }
