#!/usr/bin/env python3
"""
fx.py
Bank of Canada FX exchange-rate engine and currency/unit conversion helpers
for AvGas Map (canonical USD/US-gal <-> CAD/L).
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.request
from typing import Any, Dict, Optional, Tuple

try:
    from .airnav_client import DEFAULT_USER_AGENT, _read_http_text, _urlopen_with_ssl_fallback
    from .db import connect_db, get_db_lock, get_default_db_path, write_tx
except ImportError:
    from airnav_client import DEFAULT_USER_AGENT, _read_http_text, _urlopen_with_ssl_fallback
    from db import connect_db, get_db_lock, get_default_db_path, write_tx

LITRES_PER_US_GAL = 3.785411784
DEFAULT_USD_CAD_RATE = 1.38
BOC_VALET_URL = "https://www.bankofcanada.ca/valet/observations/FXUSDCAD/json?recent=5"
FX_CACHE_TTL_SECONDS = 12 * 3600

FX_PAIR_USD_CAD = "FXUSDCAD"
ALLOWED_FX_HOSTS = frozenset({"www.bankofcanada.ca"})
MIN_VALID_USD_CAD = 0.80
MAX_VALID_USD_CAD = 2.50
FX_FETCH_ERROR_COOLDOWN_SECONDS = 300.0
FX_MAX_RESPONSE_BYTES = 256 * 1024

_STORES_LOCK = threading.Lock()
_FX_STORES: Dict[str, "FXStore"] = {}


def cad_per_litre_to_usd_per_gal(
    cad_per_litre: float,
    usd_cad: Optional[float] = DEFAULT_USD_CAD_RATE,
) -> float:
    """Convert a fuel price in CAD/L to canonical USD/US-gal (rounded to 4 decimals)."""
    rate = DEFAULT_USD_CAD_RATE if usd_cad is None else float(usd_cad)
    if rate <= 0:
        raise ValueError("usd_cad exchange rate must be positive")
    price = float(cad_per_litre)
    return round((price * LITRES_PER_US_GAL) / rate, 4)


def usd_per_gal_to_cad_per_litre(
    usd_per_gal: float,
    usd_cad: Optional[float] = DEFAULT_USD_CAD_RATE,
) -> float:
    """Convert a fuel price in USD/US-gal to CAD/L (rounded to 3 decimals)."""
    rate = DEFAULT_USD_CAD_RATE if usd_cad is None else float(usd_cad)
    if rate <= 0:
        raise ValueError("usd_cad exchange rate must be positive")
    price = float(usd_per_gal)
    return round((price * rate) / LITRES_PER_US_GAL, 3)


def fetch_bank_of_canada_usd_cad(timeout: int = 8) -> Tuple[float, Optional[str]]:
    """Fetch the latest valid USD/CAD observation from the Bank of Canada Valet API."""
    req = urllib.request.Request(
        BOC_VALET_URL,
        headers={
            "User-Agent": DEFAULT_USER_AGENT,
            "Accept": "application/json",
        },
    )
    with _urlopen_with_ssl_fallback(
        req,
        timeout=timeout,
        allowed_hosts=ALLOWED_FX_HOSTS,
    ) as resp:
        raw_text = _read_http_text(resp, max_bytes=FX_MAX_RESPONSE_BYTES)

    payload = json.loads(raw_text)
    observations = payload.get("observations") if isinstance(payload, dict) else None
    if not isinstance(observations, list) or not observations:
        raise ValueError("Bank of Canada FX response contained no observations")

    for obs in reversed(observations):
        if not isinstance(obs, dict):
            continue
        fx_node = obs.get(FX_PAIR_USD_CAD)
        if not isinstance(fx_node, dict):
            continue
        raw_val = fx_node.get("v")
        if raw_val is None or str(raw_val).strip() == "":
            continue
        try:
            rate = float(raw_val)
        except (TypeError, ValueError):
            continue
        if MIN_VALID_USD_CAD <= rate <= MAX_VALID_USD_CAD:
            as_of = str(obs.get("d") or "").strip() or None
            return rate, as_of

    raise ValueError("Bank of Canada FX response contained no valid FXUSDCAD observation")


class FXStore:
    """SQLite-backed + in-memory cache for Bank of Canada FX exchange rates."""

    def __init__(self, db_path: Optional[str] = None) -> None:
        self.db_path = os.path.abspath(db_path or get_default_db_path())
        self._mem_lock = threading.Lock()
        self._mem_cache: Dict[str, Dict[str, Any]] = {}
        self._last_error_at: float = 0.0
        self._init_db()

    def _init_db(self) -> None:
        with get_db_lock(self.db_path):
            conn = connect_db(self.db_path)
            try:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS fx_rates ("
                    "pair TEXT PRIMARY KEY, "
                    "rate REAL NOT NULL, "
                    "as_of TEXT, "
                    "source TEXT, "
                    "fetched_at REAL NOT NULL)"
                )
            finally:
                conn.close()

    def clear_memory_cache(self) -> None:
        with self._mem_lock:
            self._mem_cache.clear()
            self._last_error_at = 0.0

    def get_cached(
        self,
        pair: str = FX_PAIR_USD_CAD,
        ttl_seconds: int = FX_CACHE_TTL_SECONDS,
    ) -> Optional[Dict[str, Any]]:
        """Return cached FX record from memory (if fresh) or SQLite."""
        clean_pair = (pair or FX_PAIR_USD_CAD).strip().upper()
        now = time.time()
        with self._mem_lock:
            mem_rec = self._mem_cache.get(clean_pair)
            if mem_rec is not None and (now - float(mem_rec.get("fetched_at", 0.0))) < ttl_seconds:
                return dict(mem_rec)

        row = None
        try:
            with get_db_lock(self.db_path):
                conn = connect_db(self.db_path)
                try:
                    row = conn.execute(
                        "SELECT pair, rate, as_of, source, fetched_at FROM fx_rates WHERE pair = ?",
                        (clean_pair,),
                    ).fetchone()
                finally:
                    conn.close()
        except Exception:
            row = None

        if row:
            try:
                rate = float(row[1])
                fetched_at = float(row[4])
            except (TypeError, ValueError):
                rate = 0.0
                fetched_at = 0.0
            if MIN_VALID_USD_CAD <= rate <= MAX_VALID_USD_CAD:
                rec = {
                    "pair": str(row[0]),
                    "rate": rate,
                    "as_of": str(row[2]).strip() if row[2] else None,
                    "source": str(row[3]).strip() if row[3] else "bank_of_canada",
                    "fetched_at": fetched_at,
                }
                with self._mem_lock:
                    self._mem_cache[clean_pair] = dict(rec)
                return rec

        with self._mem_lock:
            if mem_rec is not None:
                return dict(mem_rec)
        return None

    def save_rate(
        self,
        pair: str,
        rate: float,
        as_of: Optional[str] = None,
        source: str = "bank_of_canada",
        fetched_at: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Persist an FX rate to SQLite and update the in-memory cache."""
        clean_pair = (pair or FX_PAIR_USD_CAD).strip().upper()
        rate_val = float(rate)
        if not (MIN_VALID_USD_CAD <= rate_val <= MAX_VALID_USD_CAD):
            raise ValueError(f"FX rate {rate_val} out of valid range [{MIN_VALID_USD_CAD}, {MAX_VALID_USD_CAD}]")
        ts = time.time() if fetched_at is None else float(fetched_at)
        as_of_clean = str(as_of).strip() if as_of else None
        source_clean = str(source or "bank_of_canada").strip() or "bank_of_canada"

        with write_tx(self.db_path) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS fx_rates ("
                "pair TEXT PRIMARY KEY, "
                "rate REAL NOT NULL, "
                "as_of TEXT, "
                "source TEXT, "
                "fetched_at REAL NOT NULL)"
            )
            conn.execute(
                "INSERT INTO fx_rates (pair, rate, as_of, source, fetched_at) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(pair) DO UPDATE SET "
                "rate = excluded.rate, "
                "as_of = excluded.as_of, "
                "source = excluded.source, "
                "fetched_at = excluded.fetched_at",
                (clean_pair, rate_val, as_of_clean, source_clean, ts),
            )

        rec = {
            "pair": clean_pair,
            "rate": rate_val,
            "as_of": as_of_clean,
            "source": source_clean,
            "fetched_at": ts,
        }
        with self._mem_lock:
            self._mem_cache[clean_pair] = dict(rec)
            self._last_error_at = 0.0

        # Keep any module-level cached FXStore for the same DB path synchronized
        with _STORES_LOCK:
            shared = _FX_STORES.get(self.db_path)
        if shared is not None and shared is not self:
            with shared._mem_lock:
                shared._mem_cache[clean_pair] = dict(rec)
                shared._last_error_at = 0.0

        return rec

    def get_usd_cad_record(
        self,
        allow_network: bool = True,
        ttl_seconds: int = FX_CACHE_TTL_SECONDS,
    ) -> Dict[str, Any]:
        """
        Resolve the active USD/CAD FX record:
        1. Fresh in-memory or SQLite cache (< ttl_seconds).
        2. Live Bank of Canada Valet API fetch when allow_network=True and not under pytest.
        3. Stale SQLite/memory cache if network fetch is disabled or fails.
        4. Safe static DEFAULT_USD_CAD_RATE fallback.
        """
        now = time.time()
        cached = self.get_cached(FX_PAIR_USD_CAD, ttl_seconds=ttl_seconds)
        if cached is not None and (now - float(cached.get("fetched_at", 0.0))) < ttl_seconds:
            return cached

        can_fetch = bool(allow_network) and not bool(os.environ.get("PYTEST_CURRENT_TEST"))
        if can_fetch:
            with self._mem_lock:
                in_cooldown = (
                    self._last_error_at > 0.0
                    and (now - self._last_error_at) < FX_FETCH_ERROR_COOLDOWN_SECONDS
                )
            if not in_cooldown:
                try:
                    rate, as_of = fetch_bank_of_canada_usd_cad(timeout=8)
                    return self.save_rate(
                        FX_PAIR_USD_CAD,
                        rate,
                        as_of=as_of,
                        source="bank_of_canada",
                        fetched_at=now,
                    )
                except Exception:
                    with self._mem_lock:
                        self._last_error_at = now

        if cached is not None:
            return cached

        return {
            "pair": FX_PAIR_USD_CAD,
            "rate": DEFAULT_USD_CAD_RATE,
            "as_of": None,
            "source": "fallback",
            "fetched_at": 0.0,
        }

    def get_usd_cad_rate(self, allow_network: bool = True) -> float:
        """Return the active USD/CAD exchange rate as a float."""
        rec = self.get_usd_cad_record(allow_network=allow_network)
        return float(rec["rate"])

    def get_snapshot(self, allow_network: bool = False) -> Dict[str, Any]:
        """Return the public FX snapshot dictionary."""
        rec = self.get_usd_cad_record(allow_network=allow_network)
        return {
            "usd_cad": round(float(rec["rate"]), 4),
            "as_of": rec.get("as_of"),
            "source": rec.get("source") or "fallback",
            "litres_per_us_gal": LITRES_PER_US_GAL,
        }


def _get_fx_store(db_path: Optional[str] = None) -> FXStore:
    norm = os.path.abspath(db_path or get_default_db_path())
    with _STORES_LOCK:
        store = _FX_STORES.get(norm)
        if store is None:
            store = FXStore(norm)
            _FX_STORES[norm] = store
        return store


def get_usd_cad_rate(
    db_path: Optional[str] = None,
    allow_network: bool = True,
) -> float:
    """Return the active USD/CAD rate (cached in memory + SQLite, refreshed from Bank of Canada)."""
    store = _get_fx_store(db_path)
    return store.get_usd_cad_rate(allow_network=allow_network)


def get_fx_snapshot(
    db_path: Optional[str] = None,
    allow_network: bool = False,
) -> Dict[str, Any]:
    """Return the public FX snapshot payload for API responses and summary metadata."""
    store = _get_fx_store(db_path)
    return store.get_snapshot(allow_network=allow_network)
