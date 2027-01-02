#!/usr/bin/env python3
"""
warmer_worker.py
Dedicated, portless background worker process for AvGas Map.
Runs the gentle AirNav cache warmer, daily Canadian 100ll.ca retail fuel sync,
selective Canadian AirNav hub fallback (CYVR/CYYZ/CZBB), FBO contact backfill,
28-day FAA NASR/SUA sync, 56-day Canadian Class F airspace sync, and 30-day
CBSA/CBP Customs AOE sync in its own isolated container writing strictly to
the shared SSD SQLite database (aerofuel.db), while the public web container
serves purely from local SQLite with AIRNAV_WARMER_ENABLED=0.
"""

from __future__ import annotations

import os
import signal
import sys


_ALLOWED_WARMER_ENV_PREFIXES = (
    "AIRNAV_",
    "FAA_NASR_",
    "CA_FUEL_",
    "CA_AIRSPACE_",
    "CUSTOMS_AOE_",
    "AEROFUEL_DATA_DIR",
    "AEROFUEL_DB_PATH",
    "AEROFUEL_LOG_FILE",
    "AEROFUEL_AUTH_EVENTS_RETENTION_DAYS",
    "TZ",
)


def _load_local_env() -> None:
    """Load strictly non-secret warmer configuration keys if a local .env exists."""
    env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if not os.path.isfile(env_path):
        return
    try:
        with open(env_path, "r", encoding="utf-8") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                if not k or not any(k == p or k.startswith(p) for p in _ALLOWED_WARMER_ENV_PREFIXES):
                    continue
                v = v.strip().strip("'\"")
                if k not in os.environ:
                    os.environ[k] = v
    except OSError:
        pass


def main() -> int:
    _load_local_env()
    os.environ.setdefault("AIRNAV_WARMER_ENABLED", "1")

    from aerofuel.core import DATA_DIR, DB_PATH, cache_warmer

    def _handle_signal(signum, _frame):
        print(f"[avgas-warmer] Received signal {signum}; shutting down cleanly...", flush=True)
        cache_warmer.stop()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    if not cache_warmer.enabled:
        print("[avgas-warmer] AIRNAV_WARMER_ENABLED is disabled; exiting.", flush=True)
        return 0

    print(
        f"[avgas-warmer] Starting dedicated background worker "
        f"(db={DB_PATH}, data_dir={DATA_DIR}, interval={cache_warmer.interval_seconds}s, "
        f"ca_fuel_sync=24h, ca_airspace_sync=56d, customs_aoe_sync=30d)",
        flush=True,
    )
    cache_warmer.run_forever(skip_initial_delay=False)
    print("[avgas-warmer] Worker stopped cleanly.", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
