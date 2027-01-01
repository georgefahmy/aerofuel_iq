"""
SQLite-backed store for verified pilot comments per FBO on an airport.
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import time
from typing import Any, Dict, List, Optional

from .db import get_db_lock, rate_limit_ip_key
from .fbo_directory import normalize_fbo_key

FBO_COMMENT_MIN_LEN = 3
FBO_COMMENT_MAX_LEN = 500
FBO_COMMENT_HOURLY_LIMIT = int(os.environ.get("FBO_COMMENT_HOURLY_LIMIT", "10"))
FBO_COMMENT_DUP_COOLDOWN_SECONDS = int(os.environ.get("FBO_COMMENT_DUP_COOLDOWN_SECONDS", "30"))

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
        self._lock = get_db_lock(self.db_path)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=15000")
        except sqlite3.DatabaseError:
            pass
        return conn

    def _init_db(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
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
                conn.commit()
            finally:
                conn.close()

    @staticmethod
    def _hash_ip(ip: str) -> str:
        norm = rate_limit_ip_key(ip)
        return hashlib.sha256(f"fbo_comment:{norm}".encode("utf-8")).hexdigest()[:24]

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
    ) -> Dict[str, Any]:
        clean_icao = (icao or "").strip().upper()
        if not clean_icao or not re.match(r"^[A-Z0-9]{3,5}$", clean_icao):
            raise ValueError("Invalid airport identifier.")

        clean_fbo = _sanitize_text(fbo_name, 80)
        fbo_key = normalize_fbo_key(clean_fbo)
        if not clean_fbo or not fbo_key:
            raise ValueError("Please specify a valid FBO name.")

        clean_comment = _sanitize_text(comment, FBO_COMMENT_MAX_LEN)
        if len(clean_comment) < FBO_COMMENT_MIN_LEN:
            raise ValueError(f"Comment must be at least {FBO_COMMENT_MIN_LEN} characters.")

        now = time.time()
        created_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
        ip_hash = self._hash_ip(ip)
        uid_int = int(user_id) if user_id is not None else None
        clean_email = str(user_email or "").strip().lower()[:254]
        author_role = "admin" if is_admin else "pilot"

        with self._lock:
            conn = self._connect()
            try:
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
                conn.commit()
            finally:
                conn.close()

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
        with self._lock:
            conn = self._connect()
            try:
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
                conn.commit()
                return {
                    "id": int(row[0]),
                    "icao": str(row[1]),
                    "fbo_key": str(row[2]),
                    "fbo_name": str(row[3]),
                }
            finally:
                conn.close()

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
