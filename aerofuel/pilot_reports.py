#!/usr/bin/env python3
"""
pilot_reports.py
SQLite-backed crowdsourced pilot fuel price reporting store for AeroFuel IQ.
Allows pilots to submit verified pump price updates with sanity bounds,
honeypot spam checks, per-IP rate limiting, and non-destructive FBO merging.
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from typing import Any, Dict, List, Optional

try:
    from .db import connect_db, get_db_lock
except ImportError:
    from db import connect_db, get_db_lock

PILOT_REPORT_TTL_SECONDS = int(os.environ.get("PILOT_REPORT_TTL_SECONDS", str(14 * 86400)))
PILOT_REPORT_MIN_PRICE = float(os.environ.get("PILOT_REPORT_MIN_PRICE", "2.0"))
PILOT_REPORT_MAX_PRICE = float(os.environ.get("PILOT_REPORT_MAX_PRICE", "20.0"))
PILOT_REPORT_IP_HOURLY_LIMIT = int(os.environ.get("PILOT_REPORT_IP_HOURLY_LIMIT", "5"))
PILOT_REPORT_DUP_COOLDOWN_SECONDS = int(os.environ.get("PILOT_REPORT_DUP_COOLDOWN_SECONDS", "1800"))

VALID_FUEL_TYPES = ("100LL", "94UL", "100UL", "100R", "Mogas", "Jet-A", "SAF")
_FUEL_LOOKUP = {f.lower(): f for f in VALID_FUEL_TYPES}
_FUEL_LOOKUP.update({"ul94": "94UL", "g100ul": "100UL", "jeta": "Jet-A", "jet a": "Jet-A"})


class PilotReportRateLimitError(RuntimeError):
    """Raised when a visitor exceeds pilot report rate or duplicate limits."""

    def __init__(self, message: str, retry_after: int = 60):
        super().__init__(message)
        self.retry_after = max(1, int(retry_after or 1))


def _strip_html(val: str) -> str:
    if not val:
        return ""
    cleaned = re.sub(r"<[^>]+>", " ", str(val))
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned.strip()


def _normalize_fuel_grade(raw: str) -> Optional[str]:
    if not raw:
        return None
    return _FUEL_LOOKUP.get(str(raw).strip().lower())


def _normalize_service(raw: str) -> str:
    s = (raw or "").strip().lower()
    if any(tok in s for tok in ("full", "fs", "truck")):
        return "Full-Serve"
    return "Self-Serve"


def _canonical_fuel_key_and_label(fuel_type: str, service_type: str):
    svc_code = "SS" if service_type == "Self-Serve" else "FS"
    if fuel_type == "100LL":
        return f"100LL_{svc_code}", f"100LL Avgas ({service_type})"
    if fuel_type == "94UL":
        return f"94UL_{svc_code}", f"94UL Unleaded ({service_type})"
    if fuel_type == "100UL":
        return f"100UL_{svc_code}", f"100UL Unleaded ({service_type})"
    if fuel_type == "100R":
        return f"100R_{svc_code}", f"100R Swift Fuel ({service_type})"
    if fuel_type == "Mogas":
        return f"MOGAS_{svc_code}", f"Mogas (Ethanol-Free {service_type})"
    if fuel_type == "SAF":
        return "SAF", f"SAF Sustainable Aviation Fuel ({service_type})"
    if fuel_type == "Jet-A":
        return "JET_A", f"Jet-A Turbine Fuel ({service_type})"
    return f"{fuel_type}_{svc_code}", f"{fuel_type} ({service_type})"


class PilotReportStore:
    """Thread- and multi-worker-safe SQLite store for pilot-submitted fuel reports."""

    def __init__(
        self,
        db_path: str,
        ttl_seconds: Optional[int] = None,
        ip_hourly_limit: Optional[int] = None,
        dup_cooldown_seconds: Optional[int] = None,
    ):
        self.db_path = os.path.abspath(db_path)
        db_dir = os.path.dirname(self.db_path)
        if db_dir:
            os.makedirs(db_dir, exist_ok=True)
        self.ttl_seconds = PILOT_REPORT_TTL_SECONDS if ttl_seconds is None else int(ttl_seconds)
        self.ip_hourly_limit = PILOT_REPORT_IP_HOURLY_LIMIT if ip_hourly_limit is None else int(ip_hourly_limit)
        self.dup_cooldown_seconds = (
            PILOT_REPORT_DUP_COOLDOWN_SECONDS if dup_cooldown_seconds is None else int(dup_cooldown_seconds)
        )
        self._lock = get_db_lock(self.db_path)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        return connect_db(self.db_path)

    def _init_db(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS pilot_reports ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "icao TEXT NOT NULL, "
                    "fbo_name TEXT NOT NULL, "
                    "fuel_type TEXT NOT NULL, "
                    "service_type TEXT NOT NULL, "
                    "price REAL NOT NULL, "
                    "notes TEXT NOT NULL DEFAULT '', "
                    "reporter_ip_hash TEXT NOT NULL, "
                    "reporter_user_id INTEGER, "
                    "reporter_email TEXT NOT NULL DEFAULT '', "
                    "reported_at REAL NOT NULL, "
                    "reported_iso TEXT NOT NULL, "
                    "status TEXT NOT NULL DEFAULT 'active')"
                )
                cols = {r[1] for r in conn.execute("PRAGMA table_info(pilot_reports)").fetchall()}
                if "reporter_user_id" not in cols:
                    conn.execute("ALTER TABLE pilot_reports ADD COLUMN reporter_user_id INTEGER")
                if "reporter_email" not in cols:
                    conn.execute("ALTER TABLE pilot_reports ADD COLUMN reporter_email TEXT NOT NULL DEFAULT ''")
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_pilot_reports_icao "
                    "ON pilot_reports(icao, status, reported_at)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_pilot_reports_ip "
                    "ON pilot_reports(reporter_ip_hash, reported_at)"
                )
            finally:
                conn.close()

    @contextmanager
    def _write_tx(self):
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                yield conn
                conn.execute("COMMIT")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise
            finally:
                conn.close()

    @staticmethod
    def _hash_ip(ip: str) -> str:
        clean_ip = (ip or "unknown").strip() or "unknown"
        return hashlib.sha256(f"aerofuel-pilot:{clean_ip}".encode("utf-8")).hexdigest()[:24]

    @staticmethod
    def _row_to_dict(row) -> Dict[str, Any]:
        return {
            "id": int(row[0]),
            "icao": row[1],
            "fbo_name": row[2],
            "fuel_type": row[3],
            "service_type": row[4],
            "price": round(float(row[5]), 2),
            "notes": row[6] or "",
            "reported_at": float(row[7]),
            "reported_iso": row[8],
            "status": row[9],
        }

    def submit_report(
        self,
        icao: str,
        fuel_type: str,
        service_type: str,
        price: Any,
        fbo_name: str = "",
        notes: str = "",
        ip: str = "unknown",
        is_admin: bool = False,
        user_id: Optional[int] = None,
        reporter_email: str = "",
    ) -> Dict[str, Any]:
        clean_icao = re.sub(r"[^A-Z0-9]", "", (icao or "").upper().strip())
        if not clean_icao:
            raise ValueError("Invalid airport ICAO code.")

        norm_fuel = _normalize_fuel_grade(fuel_type)
        if not norm_fuel:
            raise ValueError(f"Unsupported fuel type. Choose one of: {', '.join(VALID_FUEL_TYPES)}.")

        norm_service = _normalize_service(service_type)

        try:
            price_val = round(float(price), 2)
        except (TypeError, ValueError):
            raise ValueError("Price must be a valid dollar amount.")

        if not (PILOT_REPORT_MIN_PRICE <= price_val <= PILOT_REPORT_MAX_PRICE):
            raise ValueError(
                f"Price must be between ${PILOT_REPORT_MIN_PRICE:.2f} and ${PILOT_REPORT_MAX_PRICE:.2f}/gal."
            )

        clean_fbo = _strip_html(fbo_name)[:80] or "Pilot Reported Pump"
        clean_notes = _strip_html(notes)[:160]
        ip_hash = self._hash_ip(ip)
        now = time.time()
        reported_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))

        with self._write_tx() as conn:
            if not is_admin:
                if self.ip_hourly_limit > 0:
                    hr_rows = conn.execute(
                        "SELECT reported_at FROM pilot_reports "
                        "WHERE reporter_ip_hash = ? AND reported_at >= ? ORDER BY reported_at ASC",
                        (ip_hash, now - 3600.0),
                    ).fetchall()
                    if len(hr_rows) >= self.ip_hourly_limit:
                        oldest = float(hr_rows[0][0])
                        retry_after = max(1, int((oldest + 3600.0) - now + 0.999))
                        raise PilotReportRateLimitError(
                            f"Pilot price report limit reached ({self.ip_hourly_limit}/hour). Try again in {retry_after}s.",
                            retry_after=retry_after,
                        )

                if self.dup_cooldown_seconds > 0:
                    dup_row = conn.execute(
                        "SELECT reported_at FROM pilot_reports "
                        "WHERE reporter_ip_hash = ? AND icao = ? AND fuel_type = ? AND service_type = ? "
                        "AND reported_at >= ? ORDER BY reported_at DESC LIMIT 1",
                        (ip_hash, clean_icao, norm_fuel, norm_service, now - self.dup_cooldown_seconds),
                    ).fetchone()
                    if dup_row:
                        retry_after = max(1, int((float(dup_row[0]) + self.dup_cooldown_seconds) - now + 0.999))
                        raise PilotReportRateLimitError(
                            f"You recently reported {norm_fuel} ({norm_service}) for {clean_icao}. Try again in {retry_after}s.",
                            retry_after=retry_after,
                        )

            clean_reporter_email = str(reporter_email or "").strip().lower()[:254]
            cur = conn.execute(
                "INSERT INTO pilot_reports "
                "(icao, fbo_name, fuel_type, service_type, price, notes, reporter_ip_hash, reporter_user_id, reporter_email, reported_at, reported_iso, status) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active')",
                (
                    clean_icao,
                    clean_fbo,
                    norm_fuel,
                    norm_service,
                    price_val,
                    clean_notes,
                    ip_hash,
                    int(user_id) if user_id is not None else None,
                    clean_reporter_email,
                    now,
                    reported_iso,
                ),
            )
            new_id = cur.lastrowid
            # A human pilot reporting live fuel clears any automated no-fuel flag
            clear_keys = list({k for k in (clean_icao, clean_icao[1:] if clean_icao.startswith("K") and len(clean_icao) == 4 else f"K{clean_icao}" if len(clean_icao) == 3 else "") if k})
            try:
                placeholders = ",".join("?" for _ in clear_keys)
                conn.execute(
                    f"DELETE FROM warmer_no_fuel_flags WHERE icao IN ({placeholders})",
                    tuple(clear_keys),
                )
            except Exception:
                pass

        return {
            "id": int(new_id),
            "icao": clean_icao,
            "fbo_name": clean_fbo,
            "fuel_type": norm_fuel,
            "service_type": norm_service,
            "price": price_val,
            "notes": clean_notes,
            "reported_at": now,
            "reported_iso": reported_iso,
            "status": "active",
        }

    def get_active_reports_for_icao(self, icao: str) -> List[Dict[str, Any]]:
        clean_icao = re.sub(r"[^A-Z0-9]", "", (icao or "").upper().strip())
        if not clean_icao:
            return []
        cutoff = time.time() - self.ttl_seconds
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT id, icao, fbo_name, fuel_type, service_type, price, notes, reported_at, reported_iso, status "
                "FROM pilot_reports WHERE icao = ? AND status = 'active' AND reported_at >= ? "
                "ORDER BY reported_at DESC, id DESC",
                (clean_icao, cutoff),
            ).fetchall()
        finally:
            conn.close()

        seen = set()
        deduped: List[Dict[str, Any]] = []
        for row in rows:
            rep = self._row_to_dict(row)
            key = (rep["fbo_name"].lower(), rep["fuel_type"], rep["service_type"])
            if key not in seen:
                seen.add(key)
                deduped.append(rep)
        return deduped

    def get_all_active_reports_by_icao(self) -> Dict[str, List[Dict[str, Any]]]:
        cutoff = time.time() - self.ttl_seconds
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT id, icao, fbo_name, fuel_type, service_type, price, notes, reported_at, reported_iso, status "
                "FROM pilot_reports WHERE status = 'active' AND reported_at >= ? "
                "ORDER BY reported_at DESC, id DESC",
                (cutoff,),
            ).fetchall()
        finally:
            conn.close()

        grouped: Dict[str, List[Dict[str, Any]]] = {}
        seen_per_icao: Dict[str, set] = {}
        for row in rows:
            rep = self._row_to_dict(row)
            icao = rep["icao"]
            seen = seen_per_icao.setdefault(icao, set())
            key = (rep["fbo_name"].lower(), rep["fuel_type"], rep["service_type"])
            if key not in seen:
                seen.add(key)
                grouped.setdefault(icao, []).append(rep)
        return grouped

    def remove_report(self, report_id: int) -> Optional[str]:
        with self._write_tx() as conn:
            row = conn.execute("SELECT icao FROM pilot_reports WHERE id = ? AND status = 'active'", (int(report_id),)).fetchone()
            if not row:
                return None
            conn.execute("UPDATE pilot_reports SET status = 'removed' WHERE id = ?", (int(report_id),))
            return row[0]

    def get_stats(self) -> Dict[str, Any]:
        now = time.time()
        cutoff = now - self.ttl_seconds
        conn = self._connect()
        try:
            active_reports = conn.execute(
                "SELECT COUNT(*) FROM pilot_reports WHERE status = 'active' AND reported_at >= ?",
                (cutoff,),
            ).fetchone()[0]
            airports_with_reports = conn.execute(
                "SELECT COUNT(DISTINCT icao) FROM pilot_reports WHERE status = 'active' AND reported_at >= ?",
                (cutoff,),
            ).fetchone()[0]
            reports_24h = conn.execute(
                "SELECT COUNT(*) FROM pilot_reports WHERE status = 'active' AND reported_at >= ?",
                (now - 86400.0,),
            ).fetchone()[0]
            total_reports = conn.execute("SELECT COUNT(*) FROM pilot_reports").fetchone()[0]
        finally:
            conn.close()

        return {
            "active_reports": int(active_reports),
            "airports_with_reports": int(airports_with_reports),
            "reports_24h": int(reports_24h),
            "total_reports": int(total_reports),
            "ttl_days": round(self.ttl_seconds / 86400.0, 1),
        }


def merge_pilot_reports_into_airport(apt: Dict[str, Any], reports: Optional[List[Dict[str, Any]]]) -> Dict[str, Any]:
    """
    Idempotently merge active pilot reports onto an airport dict without mutating
    the underlying AirNav FBO records.
    """
    merged = dict(apt)
    base_fbos = [
        dict(fbo)
        for fbo in (merged.get("fbos") or [])
        if isinstance(fbo, dict) and not fbo.get("pilot_reported")
    ]

    active = reports or []
    pilot_fbos: List[Dict[str, Any]] = []
    if active:
        by_fbo: Dict[str, List[Dict[str, Any]]] = {}
        for rep in active:
            fname = rep.get("fbo_name") or "Pilot Reported Pump"
            by_fbo.setdefault(fname, []).append(rep)

        for fname, reps in by_fbo.items():
            fuels_dict: Dict[str, Any] = {}
            newest_iso = ""
            extra_notes = []
            for rep in reps:
                fkey, flabel = _canonical_fuel_key_and_label(rep["fuel_type"], rep["service_type"])
                fuels_dict[fkey] = {
                    "price": round(float(rep["price"]), 2),
                    "type": rep["fuel_type"],
                    "service": rep["service_type"],
                    "label": flabel,
                    "pilot_reported": True,
                    "reported_at": rep["reported_iso"],
                }
                if rep["reported_iso"] > newest_iso:
                    newest_iso = rep["reported_iso"]
                if rep.get("notes") and rep["notes"] not in extra_notes:
                    extra_notes.append(rep["notes"])

            note_parts = ["Pilot Reported"]
            if newest_iso:
                note_parts.append(f"Reported: {newest_iso[:10]}")
            if extra_notes:
                note_parts.append(extra_notes[0])

            pilot_fbos.append({
                "name": fname,
                "brand": "Pilot Reported",
                "phone": "N/A",
                "notes": " • ".join(note_parts),
                "quote_date": newest_iso[:10] if newest_iso else None,
                "pilot_reported": True,
                "fuels": fuels_dict,
            })

    combined_fbos = pilot_fbos + base_fbos
    merged["fbos"] = combined_fbos

    ll_prices: List[float] = []
    piston_prices: List[float] = []
    avail = set()
    for fbo in combined_fbos:
        for _fk, fobj in (fbo.get("fuels") or {}).items():
            if not isinstance(fobj, dict):
                continue
            ftype = fobj.get("type")
            pval = fobj.get("price")
            if ftype and pval is not None:
                avail.add(ftype)
                if ftype not in ("Jet-A", "SAF"):
                    pnum = float(pval)
                    piston_prices.append(pnum)
                    if ftype == "100LL":
                        ll_prices.append(pnum)

    merged["fuels_available"] = sorted(avail)
    best_pool = ll_prices or piston_prices
    merged["best_price"] = round(min(best_pool), 2) if best_pool else None
    if "100LL" in avail:
        merged["primary_fuel"] = "100LL"
    elif piston_prices:
        piston_only = [f for f in merged["fuels_available"] if f not in ("Jet-A", "SAF")]
        merged["primary_fuel"] = piston_only[0] if piston_only else "None"
    else:
        merged["primary_fuel"] = "None"

    if active:
        merged["no_fuel_reported"] = False
        merged["has_pilot_reports"] = True
        merged["pilot_report_count"] = len(active)
        newest_rep_iso = max(r["reported_iso"] for r in active)
        cur_fetched = merged.get("fetched_at") or ""
        if newest_rep_iso > cur_fetched:
            merged["fetched_at"] = newest_rep_iso
            merged["last_updated"] = newest_rep_iso[:10]
    else:
        merged["has_pilot_reports"] = False
        merged["pilot_report_count"] = 0

    return merged
