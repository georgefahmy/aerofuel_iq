#!/usr/bin/env python3
"""
price_intelligence.py
Historical fuel price tracking (time-series snapshots in aerofuel.db) and
1-click pilot price confirmations with anti-abuse rate limiting.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from typing import Any, Dict, List, Optional, Tuple

try:
    from .db import connect_db, get_db_lock, init_cache_tables, rate_limit_ip_key, write_tx
except ImportError:
    from db import connect_db, get_db_lock, init_cache_tables, rate_limit_ip_key, write_tx


PISTON_FUEL_GRADES = ("100LL", "94UL", "100UL", "100R", "Mogas")
ALL_FUEL_GRADES = ("100LL", "94UL", "100UL", "100R", "Mogas", "Jet-A", "SAF")
_FUEL_LOOKUP: Dict[str, str] = {f.lower(): f for f in ALL_FUEL_GRADES}
_FUEL_LOOKUP.update({"ul94": "94UL", "g100ul": "100UL", "avgas": "100LL", "jet a": "Jet-A", "jeta": "Jet-A", "jet-a1": "Jet-A"})

DEFAULT_CONFIRM_TTL_DAYS = 14
DEFAULT_CONFIRM_COOLDOWN_SECONDS = 86400
DEFAULT_CONFIRM_DAILY_LIMIT = 30


class PriceConfirmationRateLimitError(RuntimeError):
    """Raised when a caller exceeds confirmation cooldown or daily cap."""

    def __init__(self, message: str, retry_after: int = 3600):
        super().__init__(message)
        self.retry_after = max(1, int(retry_after))


def _normalize_fuel_grade(raw: str) -> Optional[str]:
    clean = (raw or "").strip().lower()
    if not clean:
        return None
    if clean in _FUEL_LOOKUP:
        return _FUEL_LOOKUP[clean]
    if "100ll" in clean:
        return "100LL"
    if "100ul" in clean or "g100" in clean:
        return "100UL"
    if "94ul" in clean or "ul94" in clean:
        return "94UL"
    if "100r" in clean:
        return "100R"
    if "mogas" in clean:
        return "Mogas"
    if "jet" in clean:
        return "Jet-A"
    if "saf" in clean:
        return "SAF"
    return None


def _normalize_piston_fuel(raw: str) -> Optional[str]:
    return _normalize_fuel_grade(raw)


def _normalize_service(raw: str) -> str:
    clean = (raw or "").strip().lower()
    if not clean or clean == "any":
        return "Any"
    if "full" in clean or clean == "fs":
        return "Full-Serve"
    return "Self-Serve"


def _upsert_price_history_row(
    conn: sqlite3.Connection,
    icao: str,
    fuel_type: str,
    service_type: str,
    price: float,
    source: str,
    recorded_day: str,
    recorded_at: float,
) -> None:
    conn.execute(
        "INSERT INTO price_history "
        "(icao, fuel_type, service_type, price, source, recorded_day, recorded_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(icao, fuel_type, service_type, recorded_day, source) DO UPDATE SET "
        "price = excluded.price, "
        "recorded_at = excluded.recorded_at",
        (
            icao,
            fuel_type,
            service_type,
            round(float(price), 2),
            source,
            recorded_day,
            float(recorded_at),
        ),
    )


def record_snapshot_in_tx(
    conn: sqlite3.Connection,
    icao: str,
    airport_data: Dict[str, Any],
    source: str = "airnav",
    recorded_at: Optional[float] = None,
    recorded_day: Optional[str] = None,
) -> int:
    """
    Extract lowest valid published fuel prices per (fuel_type, service_type) from an airport
    record across all grades (100LL, 94UL, 100UL, 100R, Mogas, Jet-A, SAF) and upsert them
    into price_history inside an existing write transaction. Returns count of rows upserted.
    """
    clean_icao = re.sub(r"[^A-Z0-9]", "", (icao or "").upper().strip())
    if not clean_icao or not isinstance(airport_data, dict):
        return 0

    ts = float(recorded_at if recorded_at is not None else time.time())
    if ts <= 0:
        ts = time.time()
    day = recorded_day
    if not day or not re.match(r"^\d{4}-\d{2}-\d{2}$", str(day).strip()):
        day = time.strftime("%Y-%m-%d", time.gmtime(ts))
    else:
        day = str(day).strip()

    best_by_pair: Dict[Tuple[str, str], float] = {}
    for fbo in airport_data.get("fbos") or []:
        if not isinstance(fbo, dict):
            continue
        if fbo.get("pilot_reported"):
            continue
        for _fk, fobj in (fbo.get("fuels") or {}).items():
            if not isinstance(fobj, dict) or fobj.get("pilot_reported"):
                continue
            norm_fuel = _normalize_fuel_grade(str(fobj.get("type") or ""))
            if not norm_fuel:
                continue
            pval = fobj.get("price")
            if pval is None:
                continue
            try:
                pnum = round(float(pval), 2)
            except (TypeError, ValueError):
                continue
            if pnum <= 0 or pnum > 30.0:
                continue
            svc = _normalize_service(str(fobj.get("service") or "Self-Serve"))
            key = (norm_fuel, svc)
            if key not in best_by_pair or pnum < best_by_pair[key]:
                best_by_pair[key] = pnum

    if not best_by_pair:
        raw_best = airport_data.get("best_price")
        if raw_best is not None:
            try:
                pnum = round(float(raw_best), 2)
                if 0 < pnum <= 30.0:
                    prim = _normalize_fuel_grade(str(airport_data.get("primary_fuel") or "")) or "100LL"
                    best_by_pair[(prim, "Any")] = pnum
            except (TypeError, ValueError):
                pass

    written = 0
    for (ftype, svc), price in best_by_pair.items():
        _upsert_price_history_row(
            conn=conn,
            icao=clean_icao,
            fuel_type=ftype,
            service_type=svc,
            price=price,
            source=source,
            recorded_day=day,
            recorded_at=ts,
        )
        written += 1
    return written


class PriceIntelligenceStore:
    """Unified SQLite-backed store for historical fuel prices and pilot confirmations."""

    def __init__(
        self,
        db_path: str,
        confirm_ttl_days: int = DEFAULT_CONFIRM_TTL_DAYS,
        per_airport_cooldown_seconds: int = DEFAULT_CONFIRM_COOLDOWN_SECONDS,
        per_ip_daily_limit: int = DEFAULT_CONFIRM_DAILY_LIMIT,
    ):
        self.db_path = db_path
        self.confirm_ttl_seconds = max(86400, int(confirm_ttl_days * 86400))
        self.confirm_ttl_days = int(confirm_ttl_days)
        self.per_airport_cooldown = int(per_airport_cooldown_seconds)
        self.per_ip_daily_limit = int(per_ip_daily_limit)
        self._lock = get_db_lock(self.db_path)
        init_cache_tables(self.db_path)

    @staticmethod
    def _hash_ip(ip: str) -> str:
        norm = rate_limit_ip_key(ip)
        return hashlib.sha256(f"aerofuel-confirm:{norm}".encode("utf-8")).hexdigest()[:24]

    def seed_history_from_cache(self, force: bool = False) -> int:
        """
        One-time baseline backfill of price_history from existing airnav_cache rows
        across all published fuel grades (including Jet-A / SAF). Returns airports seeded.
        """
        conn = connect_db(self.db_path)
        try:
            flag_row = conn.execute(
                "SELECT value FROM kv_state WHERE key = 'seeded_price_history_v2'"
            ).fetchone()
            if flag_row and not force:
                return 0
            rows = conn.execute(
                "SELECT icao, cached_at, last_updated, data_json FROM airnav_cache WHERE is_negative = 0"
            ).fetchall()
        finally:
            conn.close()

        seeded = 0
        with write_tx(self.db_path) as conn:
            for row_icao, cached_at, last_updated, raw_json in rows:
                try:
                    data = json.loads(raw_json)
                except Exception:
                    continue
                if not isinstance(data, dict):
                    continue
                icao = (row_icao or data.get("icao") or "").upper().strip()
                if not icao:
                    continue
                day_hint = last_updated or data.get("last_updated")
                written = record_snapshot_in_tx(
                    conn=conn,
                    icao=icao,
                    airport_data=data,
                    source="airnav",
                    recorded_at=float(cached_at or time.time()),
                    recorded_day=day_hint,
                )
                if written > 0:
                    seeded += 1
            conn.execute(
                "INSERT INTO kv_state (key, value) VALUES ('seeded_price_history_v2', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (json.dumps({"seeded_airports": seeded, "at": time.time()}),),
            )
        return seeded

    def record_point(
        self,
        icao: str,
        fuel_type: str,
        service_type: str,
        price: float,
        source: str = "pilot",
        recorded_at: Optional[float] = None,
        recorded_day: Optional[str] = None,
    ) -> bool:
        """Upsert a single fuel price snapshot into price_history."""
        clean_icao = re.sub(r"[^A-Z0-9]", "", (icao or "").upper().strip())
        norm_fuel = _normalize_fuel_grade(fuel_type)
        if not clean_icao or not norm_fuel:
            return False
        try:
            pnum = round(float(price), 2)
        except (TypeError, ValueError):
            return False
        if pnum <= 0 or pnum > 30.0:
            return False
        svc = _normalize_service(service_type)
        ts = float(recorded_at if recorded_at is not None else time.time())
        day = recorded_day or time.strftime("%Y-%m-%d", time.gmtime(ts))
        with write_tx(self.db_path) as conn:
            _upsert_price_history_row(conn, clean_icao, norm_fuel, svc, pnum, source, day, ts)
        return True

    @staticmethod
    def _build_grade_series(
        grade: str,
        raw_series: List[Tuple[str, float, str, float]],
        req_days: int,
    ) -> Dict[str, Any]:
        """Aggregate daily lowest-price time-series and 30d/90d summary metrics for one fuel grade."""
        daily_map: Dict[str, Dict[str, Any]] = {}
        for r_day, r_price, r_src, r_at in raw_series:
            existing = daily_map.get(r_day)
            if existing is None or r_price < existing["price"]:
                daily_map[r_day] = {
                    "date": r_day,
                    "price": r_price,
                    "source": r_src,
                    "recorded_at": r_at,
                }

        all_points = [daily_map[k] for k in sorted(daily_map.keys())]
        now = time.time()
        cutoff_now = now - (req_days * 86400)
        windowed = [p for p in all_points if p["recorded_at"] >= cutoff_now]
        if not windowed and all_points:
            latest_ts = all_points[-1]["recorded_at"]
            cutoff_rel = latest_ts - (req_days * 86400)
            windowed = [p for p in all_points if p["recorded_at"] >= cutoff_rel]

        points = [
            {
                "date": p["date"],
                "price": p["price"],
                "source": ("feed" if str(p["source"] or "").strip().lower() == "airnav" else p["source"]),
            }
            for p in windowed
        ]

        if not windowed:
            return {
                "fuel_type": grade,
                "points": [],
                "current_price": None,
                "avg_30d": None,
                "min_90d": None,
                "max_90d": None,
                "delta_vs_30d": None,
                "trend": "flat",
                "sample_count": 0,
            }

        latest_ts = windowed[-1]["recorded_at"]
        cutoff_30d = latest_ts - (30 * 86400)
        recent_30d = [p["price"] for p in windowed if p["recorded_at"] >= cutoff_30d]
        if not recent_30d:
            recent_30d = [p["price"] for p in windowed]

        current_price = round(windowed[-1]["price"], 2)
        avg_30d = round(sum(recent_30d) / len(recent_30d), 2)
        min_90d = round(min(p["price"] for p in windowed), 2)
        max_90d = round(max(p["price"] for p in windowed), 2)

        delta_vs_30d: Optional[float] = None
        trend = "flat"
        if len(windowed) >= 2:
            delta_vs_30d = round(current_price - avg_30d, 2)
            if delta_vs_30d <= -0.05:
                trend = "down"
            elif delta_vs_30d >= 0.05:
                trend = "up"

        return {
            "fuel_type": grade,
            "points": points,
            "current_price": current_price,
            "avg_30d": avg_30d,
            "min_90d": min_90d,
            "max_90d": max_90d,
            "delta_vs_30d": delta_vs_30d,
            "trend": trend,
            "sample_count": len(points),
        }

    def get_airport_history(
        self,
        icao: str,
        fuel_type: str = "all",
        days: int = 90,
    ) -> Dict[str, Any]:
        """Return aggregated daily time-series and 30d/90d metrics across all published fuel grades."""
        clean_icao = re.sub(r"[^A-Z0-9]", "", (icao or "").upper().strip())
        req_days = max(7, min(365, int(days or 90)))
        req_filter = (fuel_type or "all").strip()
        norm_explicit = None if req_filter.lower() == "all" else _normalize_fuel_grade(req_filter)

        conn = connect_db(self.db_path)
        try:
            rows = conn.execute(
                "SELECT fuel_type, service_type, price, source, recorded_day, recorded_at "
                "FROM price_history WHERE icao = ? ORDER BY recorded_day ASC, recorded_at ASC",
                (clean_icao,),
            ).fetchall()
        finally:
            conn.close()

        # Group by fuel_type
        by_grade: Dict[str, List[Tuple[str, float, str, float]]] = {}
        for r_fuel, _r_svc, r_price, r_src, r_day, r_at in rows:
            by_grade.setdefault(r_fuel, []).append(
                (str(r_day), round(float(r_price), 2), str(r_src or "airnav"), float(r_at or 0.0))
            )

        ordered_grades = [g for g in ALL_FUEL_GRADES if by_grade.get(g)]
        for g in sorted(by_grade.keys()):
            if g not in ordered_grades and by_grade.get(g):
                ordered_grades.append(g)

        series_map: Dict[str, Dict[str, Any]] = {}
        for g in ordered_grades:
            built = self._build_grade_series(g, by_grade[g], req_days)
            if built["sample_count"] > 0:
                series_map[g] = built

        available_fuels = list(series_map.keys())

        selected_grade: Optional[str] = None
        if norm_explicit and norm_explicit in series_map:
            selected_grade = norm_explicit
        elif norm_explicit:
            selected_grade = norm_explicit
        elif available_fuels:
            selected_grade = available_fuels[0]

        active_series = series_map.get(selected_grade) if selected_grade else None
        if not active_series:
            active_series = {
                "fuel_type": selected_grade or (norm_explicit or "100LL"),
                "points": [],
                "current_price": None,
                "avg_30d": None,
                "min_90d": None,
                "max_90d": None,
                "delta_vs_30d": None,
                "trend": "flat",
                "sample_count": 0,
            }

        return {
            "icao": clean_icao,
            "fuel_type": active_series["fuel_type"],
            "days": req_days,
            "points": active_series["points"],
            "current_price": active_series["current_price"],
            "avg_30d": active_series["avg_30d"],
            "min_90d": active_series["min_90d"],
            "max_90d": active_series["max_90d"],
            "delta_vs_30d": active_series["delta_vs_30d"],
            "trend": active_series["trend"],
            "sample_count": active_series["sample_count"],
            "available_fuels": available_fuels,
            "series": series_map,
        }

    def confirm_price(
        self,
        icao: str,
        fuel_type: str,
        service_type: str,
        price: Any,
        ip: str = "unknown",
        is_admin: bool = False,
        user_id: Optional[int] = None,
        confirmer_email: str = "",
    ) -> Dict[str, Any]:
        """Record a 1-click pilot confirmation that the displayed fuel price is still accurate."""
        clean_icao = re.sub(r"[^A-Z0-9]", "", (icao or "").upper().strip())
        if not clean_icao:
            raise ValueError("Invalid airport ICAO code.")

        norm_fuel = _normalize_fuel_grade(fuel_type)
        if not norm_fuel:
            raise ValueError(f"Unsupported fuel type for confirmation. Supported: {', '.join(ALL_FUEL_GRADES)}.")

        try:
            price_val = round(float(price), 2)
        except (TypeError, ValueError):
            raise ValueError("Price must be a valid dollar amount.")

        if price_val < 2.00 or price_val > 20.00:
            raise ValueError("Price must be between $2.00 and $20.00 per gallon.")

        norm_service = _normalize_service(service_type)
        now = time.time()
        iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
        day = time.strftime("%Y-%m-%d", time.gmtime(now))
        ip_hash = self._hash_ip(ip)

        with write_tx(self.db_path) as conn:
            if not is_admin:
                recent_airport = conn.execute(
                    "SELECT confirmed_at FROM price_confirmations "
                    "WHERE confirmer_ip_hash = ? AND icao = ? AND fuel_type = ? "
                    "AND ABS(price - ?) <= 0.01 AND confirmed_at > ? "
                    "ORDER BY confirmed_at DESC LIMIT 1",
                    (ip_hash, clean_icao, norm_fuel, price_val, now - self.per_airport_cooldown),
                ).fetchone()
                if recent_airport:
                    wait_s = max(60, int(self.per_airport_cooldown - (now - float(recent_airport[0]))))
                    raise PriceConfirmationRateLimitError(
                        f"You already confirmed {clean_icao} at ${price_val:.2f} recently. Try again in {max(1, round(wait_s / 3600))}h.",
                        retry_after=wait_s,
                    )

                day_count = conn.execute(
                    "SELECT COUNT(*) FROM price_confirmations "
                    "WHERE confirmer_ip_hash = ? AND confirmed_at > ?",
                    (ip_hash, now - 86400),
                ).fetchone()[0]
                if int(day_count) >= self.per_ip_daily_limit:
                    raise PriceConfirmationRateLimitError(
                        "Daily price confirmation limit reached for your connection. Please try again later.",
                        retry_after=3600,
                    )

            clean_uid = int(user_id) if user_id is not None else None
            clean_email = str(confirmer_email or "").strip().lower()[:254]
            conn.execute(
                "INSERT INTO price_confirmations "
                "(icao, fuel_type, service_type, price, confirmer_ip_hash, confirmed_at, confirmed_iso, confirmer_user_id, confirmer_email) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (clean_icao, norm_fuel, norm_service, price_val, ip_hash, now, iso, clean_uid, clean_email),
            )
            _upsert_price_history_row(
                conn=conn,
                icao=clean_icao,
                fuel_type=norm_fuel,
                service_type=norm_service,
                price=price_val,
                source="confirmed",
                recorded_day=day,
                recorded_at=now,
            )

        summary = self.get_confirmation_summary(clean_icao)
        return summary

    def get_confirmation_summary(self, icao: str) -> Dict[str, Any]:
        """Return active confirmation count (within TTL) and latest confirmation metadata."""
        clean_icao = re.sub(r"[^A-Z0-9]", "", (icao or "").upper().strip())
        if not clean_icao:
            return {
                "confirm_count": 0,
                "last_confirmed_at": None,
                "last_confirmed_iso": None,
                "confirmed_price": None,
                "confirmed_fuel_type": None,
                "confirmed_service_type": None,
            }
        cutoff = time.time() - self.confirm_ttl_seconds
        with self._lock:
            conn = connect_db(self.db_path)
            try:
                latest = conn.execute(
                    "SELECT price, fuel_type, service_type, confirmed_at, confirmed_iso "
                    "FROM price_confirmations "
                    "WHERE icao = ? "
                    "ORDER BY confirmed_at DESC, id DESC LIMIT 1",
                    (clean_icao,),
                ).fetchone()
                active_count = 0
                if latest:
                    latest_price = round(float(latest[0]), 2)
                    latest_fuel = latest[1]
                    active_count = int(
                        conn.execute(
                            "SELECT COUNT(*) FROM price_confirmations "
                            "WHERE icao = ? AND confirmed_at >= ? "
                            "AND fuel_type = ? AND ABS(price - ?) <= 0.01",
                            (clean_icao, cutoff, latest_fuel, latest_price),
                        ).fetchone()[0]
                        or 0
                    )
            finally:
                conn.close()

        if not latest:
            return {
                "confirm_count": 0,
                "last_confirmed_at": None,
                "last_confirmed_iso": None,
                "confirmed_price": None,
                "confirmed_fuel_type": None,
                "confirmed_service_type": None,
            }
        return {
            "confirm_count": active_count,
            "last_confirmed_at": latest[4],
            "last_confirmed_iso": latest[4],
            "confirmed_price": round(float(latest[0]), 2),
            "confirmed_fuel_type": latest[1],
            "confirmed_service_type": latest[2],
        }

    def get_all_confirmation_summaries(self) -> Dict[str, Dict[str, Any]]:
        """Return confirmation summaries keyed by ICAO (retaining latest timestamp + active TTL count)."""
        cutoff = time.time() - self.confirm_ttl_seconds
        with self._lock:
            conn = connect_db(self.db_path)
            try:
                rows = conn.execute(
                    "SELECT icao, price, fuel_type, service_type, confirmed_at, confirmed_iso "
                    "FROM price_confirmations "
                    "ORDER BY confirmed_at DESC, id DESC"
                ).fetchall()
            finally:
                conn.close()

        summaries: Dict[str, Dict[str, Any]] = {}
        for icao, price, fuel_type, service_type, cat, ciso in rows:
            p_round = round(float(price), 2)
            is_active = 1 if (cat is not None and float(cat) >= cutoff) else 0
            if icao not in summaries:
                summaries[icao] = {
                    "confirm_count": is_active,
                    "last_confirmed_at": ciso,
                    "last_confirmed_iso": ciso,
                    "confirmed_price": p_round,
                    "confirmed_fuel_type": fuel_type,
                    "confirmed_service_type": service_type,
                }
            elif (
                is_active
                and fuel_type == summaries[icao]["confirmed_fuel_type"]
                and abs(p_round - summaries[icao]["confirmed_price"]) <= 0.01
            ):
                summaries[icao]["confirm_count"] += 1
        return summaries

    def get_stats(self) -> Dict[str, Any]:
        """Return health & admin telemetry metrics for price history & confirmations."""
        now = time.time()
        cutoff_ttl = now - self.confirm_ttl_seconds
        cutoff_24h = now - 86400
        with self._lock:
            conn = connect_db(self.db_path)
            try:
                history_points = conn.execute("SELECT COUNT(*) FROM price_history").fetchone()[0]
                history_airports = conn.execute("SELECT COUNT(DISTINCT icao) FROM price_history").fetchone()[0]
                active_confirmations = conn.execute(
                    "SELECT COUNT(*) FROM price_confirmations WHERE confirmed_at >= ?",
                    (cutoff_ttl,),
                ).fetchone()[0]
                confirmations_24h = conn.execute(
                    "SELECT COUNT(*) FROM price_confirmations WHERE confirmed_at >= ?",
                    (cutoff_24h,),
                ).fetchone()[0]
                confirmed_airports = conn.execute(
                    "SELECT COUNT(DISTINCT icao) FROM price_confirmations WHERE confirmed_at >= ?",
                    (cutoff_ttl,),
                ).fetchone()[0]
            finally:
                conn.close()

        return {
            "history_points": int(history_points),
            "history_airports": int(history_airports),
            "active_confirmations": int(active_confirmations),
            "confirmations_24h": int(confirmations_24h),
            "confirmed_airports": int(confirmed_airports),
            "confirm_ttl_days": self.confirm_ttl_days,
        }
