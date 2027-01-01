"""
SQLite-backed store for verified pilot comments per FBO on an airport.
"""

from __future__ import annotations

import os
import re
import sqlite3
import time
from typing import Any, Dict, Iterable, List, Optional

try:
    from .db import connect_db, get_db_lock, hmac_ip_hash, write_tx
    from .fbo_directory import normalize_fbo_key
except ImportError:
    from db import connect_db, get_db_lock, hmac_ip_hash, write_tx
    from fbo_directory import normalize_fbo_key

FBO_COMMENT_MIN_LEN = 3
FBO_COMMENT_MAX_LEN = 500
FBO_COMMENT_HOURLY_LIMIT = int(os.environ.get("FBO_COMMENT_HOURLY_LIMIT", "10"))
FBO_COMMENT_DUP_COOLDOWN_SECONDS = int(os.environ.get("FBO_COMMENT_DUP_COOLDOWN_SECONDS", "30"))
FBO_COMMENT_MAX_DISTINCT_FBOS_PER_AIRPORT = int(
    os.environ.get("FBO_COMMENT_MAX_DISTINCT_FBOS_PER_AIRPORT", "25")
)

_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _sanitize_text(raw: Any, max_len: int) -> str:
    text = str(raw or "")
    text = _HTML_TAG_RE.sub("", text)
    # Normalize CRLF/tabs while preserving clean single spaces/newlines
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()[:max_len]


class FBOCommentRateLimitError(Exception):
    """Raised when a pilot exceeds per-hour or duplicate cooldown limits."""

    def __init__(self, message: str, retry_after: int = 60):
        super().__init__(message)
        self.retry_after = max(1, int(retry_after))


class FBOCommentStore:
    """Thread- and multi-worker-safe SQLite store for per-FBO pilot comments."""

    def __init__(
        self,
        db_path: str,
        hourly_limit: Optional[int] = None,
        dup_cooldown_seconds: Optional[int] = None,
        max_distinct_fbos_per_airport: Optional[int] = None,
    ):
        self.db_path = os.path.abspath(db_path)
        db_dir = os.path.dirname(self.db_path)
        if db_dir:
            os.makedirs(db_dir, exist_ok=True)
        self.hourly_limit = FBO_COMMENT_HOURLY_LIMIT if hourly_limit is None else int(hourly_limit)
        self.dup_cooldown_seconds = (
            FBO_COMMENT_DUP_COOLDOWN_SECONDS
            if dup_cooldown_seconds is None
            else int(dup_cooldown_seconds)
        )
        self.max_distinct_fbos_per_airport = (
            FBO_COMMENT_MAX_DISTINCT_FBOS_PER_AIRPORT
            if max_distinct_fbos_per_airport is None
            else max(0, int(max_distinct_fbos_per_airport))
        )
        self._lock = get_db_lock(self.db_path)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        return connect_db(self.db_path)

    def _init_db(self) -> None:
        with write_tx(self.db_path) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS fbo_comments ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "icao TEXT NOT NULL, "
                "fbo_key TEXT NOT NULL, "
                "fbo_name TEXT NOT NULL, "
                "comment TEXT NOT NULL, "
                "author_role TEXT NOT NULL DEFAULT 'pilot', "
                "user_id INTEGER, "
                "user_email TEXT NOT NULL DEFAULT '', "
                "ip_hash TEXT NOT NULL DEFAULT '', "
                "created_at REAL NOT NULL, "
                "created_iso TEXT NOT NULL, "
                "status TEXT NOT NULL DEFAULT 'active')"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_fbo_comments_icao_key "
                "ON fbo_comments (icao, fbo_key, status, created_at DESC)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_fbo_comments_user "
                "ON fbo_comments (user_id, status, created_at DESC)"
            )

    @staticmethod
    def _hash_ip(ip: str) -> str:
        return hmac_ip_hash("fbo_comment", ip)

    @staticmethod
    def _row_to_public_dict(
        row: tuple,
        viewer_user_id: Optional[int] = None,
        viewer_is_admin: bool = False,
    ) -> Dict[str, Any]:
        cid, icao, fbo_key, fbo_name, comment, author_role, user_id, created_at, created_iso = row
        uid_int = int(user_id) if user_id is not None else None
        is_mine = bool(viewer_user_id is not None and uid_int is not None and int(viewer_user_id) == uid_int)
        role_clean = str(author_role or "pilot").strip().lower()
        author_label = "Admin" if role_clean == "admin" else "Verified Pilot"
        return {
            "id": int(cid),
            "icao": str(icao),
            "fbo_key": str(fbo_key),
            "fbo_name": str(fbo_name),
            "comment": str(comment),
            "author_label": author_label,
            "created_at": float(created_at),
            "created_iso": str(created_iso),
            "is_mine": is_mine,
            "can_delete": bool(is_mine or viewer_is_admin),
        }

    def add_comment(
        self,
        icao: str,
        fbo_name: str,
        comment: Any,
        *,
        user_id: Optional[int] = None,
        user_email: str = "",
        ip: str = "unknown",
        is_admin: bool = False,
        allowed_fbo_names: Optional[Iterable[str]] = None,
    ) -> Dict[str, Any]:
        clean_icao = (icao or "").strip().upper()
        if not clean_icao or not re.match(r"^[A-Z0-9]{3,5}$", clean_icao):
            raise ValueError("Invalid airport identifier.")

        clean_fbo = _sanitize_text(fbo_name, 80)
        fbo_key = normalize_fbo_key(clean_fbo)
        if not clean_fbo or not fbo_key:
            raise ValueError("Please specify a valid FBO name.")

        if allowed_fbo_names is not None:
            allowed_map: Dict[str, str] = {}
            for cand in allowed_fbo_names:
                cand_clean = _sanitize_text(cand, 80)
                cand_key = normalize_fbo_key(cand_clean)
                if cand_key and cand_key not in allowed_map:
                    allowed_map[cand_key] = cand_clean
            if allowed_map:
                if fbo_key not in allowed_map:
                    raise ValueError("Please select a valid FBO for this airport.")
                clean_fbo = allowed_map[fbo_key]

        clean_comment = _sanitize_text(comment, FBO_COMMENT_MAX_LEN)
        if len(clean_comment) < FBO_COMMENT_MIN_LEN:
            raise ValueError(f"Comment must be at least {FBO_COMMENT_MIN_LEN} characters.")

        now = time.time()
        created_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
        ip_hash = self._hash_ip(ip)
        uid_int = int(user_id) if user_id is not None else None
        clean_email = str(user_email or "").strip().lower()[:254]
        author_role = "admin" if is_admin else "pilot"

        with write_tx(self.db_path) as conn:
            if not is_admin:
                if self.hourly_limit > 0:
                    if uid_int is not None:
                        hr_rows = conn.execute(
                            "SELECT created_at FROM fbo_comments "
                            "WHERE (user_id = ? OR ip_hash = ?) AND created_at >= ? "
                            "ORDER BY created_at ASC",
                            (uid_int, ip_hash, now - 3600.0),
                        ).fetchall()
                    else:
                        hr_rows = conn.execute(
                            "SELECT created_at FROM fbo_comments "
                            "WHERE ip_hash = ? AND created_at >= ? ORDER BY created_at ASC",
                            (ip_hash, now - 3600.0),
                        ).fetchall()
                    if len(hr_rows) >= self.hourly_limit:
                        oldest = float(hr_rows[0][0])
                        retry_after = max(1, int((oldest + 3600.0) - now + 0.999))
                        raise FBOCommentRateLimitError(
                            f"Comment rate limit reached ({self.hourly_limit}/hour). Try again in {retry_after}s.",
                            retry_after=retry_after,
                        )

                if self.dup_cooldown_seconds > 0:
                    dup_row = conn.execute(
                        "SELECT created_at FROM fbo_comments "
                        "WHERE (user_id = ? OR ip_hash = ?) AND icao = ? AND fbo_key = ? "
                        "AND created_at >= ? AND status = 'active' "
                        "ORDER BY created_at DESC LIMIT 1",
                        (uid_int if uid_int is not None else -1, ip_hash, clean_icao, fbo_key, now - self.dup_cooldown_seconds),
                    ).fetchone()
                    if dup_row:
                        retry_after = max(1, int((float(dup_row[0]) + self.dup_cooldown_seconds) - now + 0.999))
                        raise FBOCommentRateLimitError(
                            f"Please wait {retry_after}s before posting another comment for this FBO.",
                            retry_after=retry_after,
                        )

                if self.max_distinct_fbos_per_airport > 0:
                    existing_keys = {
                        str(r[0])
                        for r in conn.execute(
                            "SELECT DISTINCT fbo_key FROM fbo_comments "
                            "WHERE icao = ? AND status = 'active'",
                            (clean_icao,),
                        ).fetchall()
                    }
                    if fbo_key not in existing_keys and len(existing_keys) >= self.max_distinct_fbos_per_airport:
                        raise ValueError(
                            f"Too many distinct FBO entries for {clean_icao}. Please select an existing FBO."
                        )

            cur = conn.execute(
                "INSERT INTO fbo_comments "
                "(icao, fbo_key, fbo_name, comment, author_role, user_id, user_email, ip_hash, created_at, created_iso, status) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active')",
                (
                    clean_icao,
                    fbo_key,
                    clean_fbo,
                    clean_comment,
                    author_role,
                    uid_int,
                    clean_email,
                    ip_hash,
                    now,
                    created_iso,
                ),
            )
            new_id = int(cur.lastrowid)

        return self._row_to_public_dict(
            (new_id, clean_icao, fbo_key, clean_fbo, clean_comment, author_role, uid_int, now, created_iso),
            viewer_user_id=uid_int,
            viewer_is_admin=is_admin,
        )

    def get_comments_for_icao(
        self,
        icao: str,
        *,
        viewer_user_id: Optional[int] = None,
        viewer_is_admin: bool = False,
        limit: int = 200,
    ) -> Dict[str, List[Dict[str, Any]]]:
        clean_icao = (icao or "").strip().upper()
        if not clean_icao:
            return {}
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT id, icao, fbo_key, fbo_name, comment, author_role, user_id, created_at, created_iso "
                "FROM fbo_comments "
                "WHERE icao = ? AND status = 'active' "
                "ORDER BY created_at DESC LIMIT ?",
                (clean_icao, max(1, min(int(limit), 500))),
            ).fetchall()
        finally:
            conn.close()

        grouped: Dict[str, List[Dict[str, Any]]] = {}
        for row in rows:
            item = self._row_to_public_dict(
                row,
                viewer_user_id=viewer_user_id,
                viewer_is_admin=viewer_is_admin,
            )
            grouped.setdefault(item["fbo_key"], []).append(item)
        return grouped

    def delete_comment(
        self,
        comment_id: int,
        *,
        icao: Optional[str] = None,
        actor_user_id: Optional[int] = None,
        is_admin: bool = False,
    ) -> Dict[str, Any]:
        clean_icao = (icao or "").strip().upper() if icao else ""
        with write_tx(self.db_path) as conn:
            row = conn.execute(
                "SELECT id, icao, fbo_key, fbo_name, user_id, status "
                "FROM fbo_comments WHERE id = ?",
                (int(comment_id),),
            ).fetchone()
            if not row or row[5] != "active":
                raise LookupError(f"Comment #{comment_id} not found.")
            if clean_icao and str(row[1]).upper() != clean_icao:
                raise LookupError(f"Comment #{comment_id} does not belong to {clean_icao}.")

            owner_uid = int(row[4]) if row[4] is not None else None
            is_owner = bool(actor_user_id is not None and owner_uid is not None and int(actor_user_id) == owner_uid)
            if not is_admin and not is_owner:
                raise PermissionError("You can only delete your own FBO comments.")

            conn.execute(
                "UPDATE fbo_comments SET status = 'removed' WHERE id = ?",
                (int(comment_id),),
            )
            return {
                "id": int(row[0]),
                "icao": str(row[1]),
                "fbo_key": str(row[2]),
                "fbo_name": str(row[3]),
            }

    def get_stats(self) -> Dict[str, int]:
        now = time.time()
        conn = self._connect()
        try:
            total = int(
                conn.execute("SELECT COUNT(*) FROM fbo_comments WHERE status = 'active'").fetchone()[0]
            )
            airports = int(
                conn.execute("SELECT COUNT(DISTINCT icao) FROM fbo_comments WHERE status = 'active'").fetchone()[0]
            )
            last_24h = int(
                conn.execute(
                    "SELECT COUNT(*) FROM fbo_comments WHERE status = 'active' AND created_at >= ?",
                    (now - 86400.0,),
                ).fetchone()[0]
            )
            return {
                "active_comments": total,
                "airports_with_comments": airports,
                "comments_24h": last_24h,
            }
        finally:
            conn.close()
