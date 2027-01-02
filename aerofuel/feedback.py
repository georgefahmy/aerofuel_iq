#!/usr/bin/env python3
"""
feedback.py
Lightweight SQLite-backed pilot feedback store and optional SMTP notification helper
for AvGas Map.
"""

from __future__ import annotations

import hashlib
import logging
import os
import queue
import re
import smtplib
import sqlite3
import threading
import time
from email.message import EmailMessage
from email import policy as email_policy
from html import escape
from typing import Any, Dict, List, Optional, Tuple

try:
    from .auth import is_smtp_configured, validate_email_address
    from .db import (
        connect_db,
        get_default_db_path,
        hmac_ip_hash,
        init_cache_tables,
        reserve_smtp_slot,
        write_tx,
    )
except ImportError:
    from auth import is_smtp_configured, validate_email_address
    from db import (
        connect_db,
        get_default_db_path,
        hmac_ip_hash,
        init_cache_tables,
        reserve_smtp_slot,
        write_tx,
    )

_logger = logging.getLogger(__name__)

VALID_FEEDBACK_CATEGORIES = ("bug", "feature", "data", "general")
VALID_FEEDBACK_STATUSES = frozenset({"new", "reviewed", "resolved", "dismissed"})
CATEGORY_LABELS = {
    "bug": "Bug Report",
    "feature": "Feature Idea",
    "data": "Airport / Data Issue",
    "general": "General Feedback",
}
DEFAULT_FEEDBACK_IP_HOURLY_LIMIT = int(os.environ.get("AEROFUEL_FEEDBACK_IP_HOURLY_LIMIT", "5"))
DEFAULT_FEEDBACK_GLOBAL_DUP_HOURLY_LIMIT = int(
    os.environ.get("AEROFUEL_FEEDBACK_GLOBAL_DUP_HOURLY_LIMIT", "3")
)
FEEDBACK_MAIL_QUEUE_MAXSIZE = 32
_FEEDBACK_MAIL_QUEUE: "queue.Queue[Tuple[FeedbackStore, Dict[str, Any]]]" = queue.Queue(
    maxsize=FEEDBACK_MAIL_QUEUE_MAXSIZE
)
_FEEDBACK_MAIL_WORKER_LOCK = threading.Lock()
_FEEDBACK_MAIL_WORKER: Optional[threading.Thread] = None


class FeedbackRateLimitError(Exception):
    """Raised when an IP exceeds the hourly feedback submission quota."""

    def __init__(self, message: str, retry_after: int = 3600):
        super().__init__(message)
        self.retry_after = max(1, int(retry_after))


class FeedbackValidationError(ValueError):
    """Raised when feedback fields fail validation."""


def _hash_ip(ip: str) -> str:
    return hmac_ip_hash("feedback", ip)


def _compute_content_hash(category: str, airport_icao: str, message: str) -> str:
    norm_msg = re.sub(r"\s+", " ", str(message or "").lower()).strip()
    payload = f"{category}|{airport_icao}|{norm_msg}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _resolve_feedback_recipient() -> str:
    explicit = os.environ.get("AEROFUEL_FEEDBACK_EMAIL", "").strip()
    if explicit:
        return explicit
    admins = os.environ.get("AEROFUEL_ADMIN_EMAILS", "").strip()
    if admins:
        first = admins.split(",")[0].strip()
        if first:
            return first
    smtp_user = os.environ.get("SMTP_USER", "").strip()
    if smtp_user:
        return smtp_user
    return ""


def send_feedback_notification_email(
    entry: Dict[str, Any],
    db_path: Optional[str] = None,
) -> Tuple[bool, str]:
    """Send an email notification for a newly submitted feedback item via configured SMTP."""
    recipient = _resolve_feedback_recipient()
    if not recipient or not is_smtp_configured():
        return False, "Feedback email notification not configured."

    smtp_user = os.environ.get("SMTP_USER", "").strip()
    smtp_pass = os.environ.get("SMTP_PASSWORD", "").strip()
    smtp_host = os.environ.get("SMTP_HOST", "smtp.gmail.com").strip() or "smtp.gmail.com"
    try:
        smtp_port = int(os.environ.get("SMTP_PORT", "587").strip() or "587")
    except ValueError:
        smtp_port = 587
    smtp_from = os.environ.get("SMTP_FROM", "").strip() or f"AvGas Map <{smtp_user}>"

    cat_key = str(entry.get("category") or "general")
    cat_label = CATEGORY_LABELS.get(cat_key, "General Feedback")
    icao = str(entry.get("airport_icao") or "").strip().upper()
    contact = str(entry.get("contact_email") or "").strip()
    message_text = str(entry.get("message") or "").strip()
    fid = entry.get("id")

    subject_suffix = f" ({icao})" if icao else ""
    subject = f"[AvGas Map Feedback #{fid}] {cat_label}{subject_suffix}"
    for hdr_val in (smtp_from, recipient, subject, contact):
        if "\r" in str(hdr_val) or "\n" in str(hdr_val):
            return False, "Invalid characters in email header."

    resolved_db_path = db_path or get_default_db_path()
    slot_ok, slot_msg = reserve_smtp_slot(
        resolved_db_path,
        category="feedback",
        recipient=recipient,
    )
    if not slot_ok:
        return False, slot_msg

    lines = [
        f"New AvGas Map feedback (#{fid})",
        f"Category: {cat_label}",
        f"Airport: {icao or 'None specified'}",
        f"From: {contact or 'Anonymous'}",
        f"IP: {entry.get('ip') or '-'}",
        "",
        "Message:",
        message_text,
    ]
    text_body = "\n".join(lines) + "\n"
    html_body = f"""
    <div style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; max-width: 560px; margin: 0 auto; padding: 20px; background: #0f172a; color: #e2e8f0; border-radius: 12px; border: 1px solid #334155;">
      <div style="font-size: 16px; font-weight: 700; color: #38bdf8; margin-bottom: 10px;">💬 AvGas Map Feedback #{escape(str(fid))}</div>
      <div style="font-size: 13px; color: #94a3b8; margin-bottom: 14px;">
        <strong>Category:</strong> {escape(cat_label)}<br>
        <strong>Airport:</strong> {escape(icao or 'None specified')}<br>
        <strong>Contact:</strong> {escape(contact or 'Anonymous')}
      </div>
      <div style="white-space: pre-wrap; font-size: 14px; line-height: 1.5; background: #1e293b; border: 1px solid rgba(148,163,184,0.2); border-radius: 8px; padding: 14px; color: #f8fafc;">{escape(message_text)}</div>
    </div>
    """

    try:
        msg = EmailMessage(policy=email_policy.SMTP)
        msg["From"] = smtp_from
        msg["To"] = recipient
        msg["Subject"] = subject
        if contact:
            msg["Reply-To"] = contact
        msg.set_content(text_body, subtype="plain", charset="utf-8")
        msg.add_alternative(html_body, subtype="html", charset="utf-8")

        try:
            from .airnav_client import _get_ssl_context
        except ImportError:
            from airnav_client import _get_ssl_context

        tls_ctx = _get_ssl_context(verify=True)
        with smtplib.SMTP(smtp_host, smtp_port, timeout=15) as server:
            server.ehlo()
            server.starttls(context=tls_ctx)
            server.ehlo()
            server.login(smtp_user, smtp_pass)
            server.send_message(msg)
        return True, "sent"
    except Exception as exc:
        return False, str(exc)


def _process_feedback_mail_item(store: "FeedbackStore", entry: Dict[str, Any]) -> Tuple[bool, str]:
    ok, reason = send_feedback_notification_email(entry, db_path=store.db_path)
    if ok:
        if entry.get("id"):
            try:
                store.mark_emailed(int(entry["id"]))
            except Exception as exc:
                _logger.warning("Failed to mark feedback #%s emailed: %s", entry.get("id"), exc)
    else:
        _logger.warning(
            "Feedback #%s email notification skipped/failed: %s",
            entry.get("id"),
            reason,
        )
    return ok, reason


def _feedback_mail_worker_loop() -> None:
    while True:
        item = _FEEDBACK_MAIL_QUEUE.get()
        try:
            store, entry = item
            _process_feedback_mail_item(store, entry)
        except Exception as exc:
            _logger.warning("Feedback mail worker error: %s", exc)
        finally:
            _FEEDBACK_MAIL_QUEUE.task_done()


def _ensure_feedback_mail_worker() -> threading.Thread:
    global _FEEDBACK_MAIL_WORKER
    with _FEEDBACK_MAIL_WORKER_LOCK:
        if _FEEDBACK_MAIL_WORKER is not None and _FEEDBACK_MAIL_WORKER.is_alive():
            return _FEEDBACK_MAIL_WORKER
        worker = threading.Thread(
            target=_feedback_mail_worker_loop,
            name="aerofuel-feedback-mail-worker",
            daemon=True,
        )
        worker.start()
        _FEEDBACK_MAIL_WORKER = worker
        return worker


class FeedbackStore:
    """SQLite-backed pilot feedback store with per-IP rate limiting and content deduplication."""

    def __init__(
        self,
        db_path: str,
        ip_hourly_limit: Optional[int] = None,
        global_dup_hourly_limit: Optional[int] = None,
    ):
        self.db_path = db_path
        self.ip_hourly_limit = (
            DEFAULT_FEEDBACK_IP_HOURLY_LIMIT
            if ip_hourly_limit is None
            else max(1, int(ip_hourly_limit))
        )
        self.global_dup_hourly_limit = (
            DEFAULT_FEEDBACK_GLOBAL_DUP_HOURLY_LIMIT
            if global_dup_hourly_limit is None
            else max(1, int(global_dup_hourly_limit))
        )
        self._init_db()

    def _init_db(self) -> None:
        init_cache_tables(self.db_path)
        with write_tx(self.db_path) as conn:
            try:
                conn.execute(
                    "ALTER TABLE pilot_feedback ADD COLUMN status TEXT NOT NULL DEFAULT 'new'"
                )
            except sqlite3.OperationalError:
                pass

    def submit_feedback(
        self,
        *,
        category: str,
        message: str,
        contact_email: str = "",
        airport_icao: str = "",
        page_context: str = "",
        user_id: Optional[int] = None,
        ip: str = "unknown",
    ) -> Dict[str, Any]:
        cat = (category or "general").strip().lower()
        if cat not in VALID_FEEDBACK_CATEGORIES:
            raise FeedbackValidationError(
                f"Invalid category '{category}'. Expected one of: {', '.join(VALID_FEEDBACK_CATEGORIES)}."
            )

        clean_msg = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", str(message or "")).strip()
        if len(clean_msg) < 5:
            raise FeedbackValidationError("Please enter at least 5 characters of feedback.")
        if len(clean_msg) > 2000:
            raise FeedbackValidationError("Feedback message must be 2,000 characters or fewer.")

        clean_email = ""
        raw_email = str(contact_email or "").strip()
        if raw_email:
            ok, norm_or_err = validate_email_address(raw_email)
            if not ok:
                raise FeedbackValidationError(norm_or_err)
            clean_email = norm_or_err

        clean_icao = re.sub(r"[^A-Z0-9]", "", str(airport_icao or "").upper().strip())[:6]
        clean_ctx = re.sub(r"[\r\n\x00-\x1f]", " ", str(page_context or "")).strip()[:120]
        clean_ip = re.sub(r"[\r\n|]+", " ", str(ip or "unknown")).strip()[:64]
        ip_hash = _hash_ip(clean_ip)
        content_hash = _compute_content_hash(cat, clean_icao, clean_msg)
        now = time.time()
        window_start = now - 3600.0

        with write_tx(self.db_path) as conn:
            recent = conn.execute(
                "SELECT COUNT(*) FROM pilot_feedback WHERE ip_hash = ? AND created_at >= ?",
                (ip_hash, window_start),
            ).fetchone()[0]
            if recent >= self.ip_hourly_limit:
                raise FeedbackRateLimitError(
                    "Too many feedback submissions from this network. Please try again later.",
                    retry_after=3600,
                )

            dup_ip = conn.execute(
                "SELECT created_at FROM pilot_feedback "
                "WHERE ip_hash = ? AND content_hash = ? AND created_at >= ? "
                "ORDER BY created_at DESC LIMIT 1",
                (ip_hash, content_hash, window_start),
            ).fetchone()
            if dup_ip:
                retry_after = max(1, int((float(dup_ip[0]) + 3600.0) - now + 0.999))
                raise FeedbackRateLimitError(
                    "Duplicate feedback already received recently. Thank you for your submission.",
                    retry_after=retry_after,
                )

            global_dups = conn.execute(
                "SELECT created_at FROM pilot_feedback "
                "WHERE content_hash = ? AND created_at >= ? "
                "ORDER BY created_at ASC",
                (content_hash, window_start),
            ).fetchall()
            if len(global_dups) >= self.global_dup_hourly_limit:
                oldest = float(global_dups[0][0])
                retry_after = max(1, int((oldest + 3600.0) - now + 0.999))
                raise FeedbackRateLimitError(
                    "This feedback has already been reported multiple times recently. Please try again later.",
                    retry_after=retry_after,
                )

            cur = conn.execute(
                "INSERT INTO pilot_feedback "
                "(category, message, contact_email, user_id, airport_icao, page_context, ip, ip_hash, content_hash, created_at, emailed) "
                "VALUES (?, ?, ?, ?, ?, ?, '', ?, ?, ?, 0)",
                (cat, clean_msg, clean_email, user_id, clean_icao, clean_ctx, ip_hash, content_hash, now),
            )
            fid = int(cur.lastrowid)

        return {
            "id": fid,
            "category": cat,
            "category_label": CATEGORY_LABELS.get(cat, "General Feedback"),
            "message": clean_msg,
            "contact_email": clean_email,
            "user_id": user_id,
            "airport_icao": clean_icao,
            "page_context": clean_ctx,
            "ip": "",
            "created_at": now,
            "created_iso": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(now)),
            "emailed": False,
            "status": "new",
        }

    def mark_emailed(self, feedback_id: int) -> None:
        with write_tx(self.db_path) as conn:
            conn.execute("UPDATE pilot_feedback SET emailed = 1 WHERE id = ?", (int(feedback_id),))

    def notify_async(self, entry: Dict[str, Any]) -> bool:
        """Enqueue email notification onto the bounded worker queue when SMTP is configured (skipped under pytest)."""
        if os.environ.get("PYTEST_CURRENT_TEST") or not is_smtp_configured():
            return False

        try:
            _FEEDBACK_MAIL_QUEUE.put_nowait((self, dict(entry)))
        except queue.Full:
            _logger.warning(
                "Feedback mail queue full (maxsize=%d); dropping email notification for feedback #%s",
                _FEEDBACK_MAIL_QUEUE.maxsize,
                entry.get("id"),
            )
            return False

        _ensure_feedback_mail_worker()
        return True

    @staticmethod
    def _row_to_dict(r: Tuple[Any, ...]) -> Dict[str, Any]:
        ts = float(r[8] or 0.0)
        raw_status = str(r[10] or "new").strip().lower() if len(r) > 10 else "new"
        status_val = raw_status if raw_status in VALID_FEEDBACK_STATUSES else "new"
        return {
            "id": int(r[0]),
            "category": r[1],
            "category_label": CATEGORY_LABELS.get(r[1], r[1]),
            "message": r[2],
            "contact_email": r[3] or "",
            "user_id": r[4],
            "airport_icao": r[5] or "",
            "page_context": r[6] or "",
            "ip": r[7] or "",
            "created_at": ts,
            "created_iso": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(ts)) if ts > 0 else "-",
            "emailed": bool(r[9]),
            "status": status_val,
        }

    def list_feedback(self, limit: int = 200, status: Optional[str] = None) -> List[Dict[str, Any]]:
        safe_limit = max(1, min(500, int(limit or 200)))
        norm_status = str(status or "").strip().lower()
        filter_status: Optional[str] = None
        if norm_status and norm_status != "all":
            if norm_status not in VALID_FEEDBACK_STATUSES:
                raise FeedbackValidationError(
                    f"Invalid feedback status '{status}'. Expected one of: {', '.join(sorted(VALID_FEEDBACK_STATUSES))}."
                )
            filter_status = norm_status

        conn = connect_db(self.db_path)
        try:
            if filter_status is not None:
                rows = conn.execute(
                    "SELECT id, category, message, contact_email, user_id, airport_icao, "
                    "page_context, ip, created_at, emailed, status "
                    "FROM pilot_feedback WHERE COALESCE(NULLIF(status, ''), 'new') = ? "
                    "ORDER BY created_at DESC, id DESC LIMIT ?",
                    (filter_status, safe_limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, category, message, contact_email, user_id, airport_icao, "
                    "page_context, ip, created_at, emailed, status "
                    "FROM pilot_feedback ORDER BY created_at DESC, id DESC LIMIT ?",
                    (safe_limit,),
                ).fetchall()
        finally:
            conn.close()

        return [self._row_to_dict(r) for r in rows]

    def count_feedback(self) -> int:
        conn = connect_db(self.db_path)
        try:
            return int(conn.execute("SELECT COUNT(*) FROM pilot_feedback").fetchone()[0])
        finally:
            conn.close()

    def count_feedback_by_status(self) -> Dict[str, int]:
        counts: Dict[str, int] = {
            "total": 0,
            "new": 0,
            "reviewed": 0,
            "resolved": 0,
            "dismissed": 0,
        }
        conn = connect_db(self.db_path)
        try:
            rows = conn.execute(
                "SELECT COALESCE(NULLIF(status, ''), 'new'), COUNT(*) "
                "FROM pilot_feedback GROUP BY COALESCE(NULLIF(status, ''), 'new')"
            ).fetchall()
        finally:
            conn.close()
        total = 0
        for st_val, cnt_val in rows:
            c = int(cnt_val or 0)
            total += c
            key = str(st_val or "new").strip().lower()
            if key in VALID_FEEDBACK_STATUSES:
                counts[key] += c
            else:
                counts["new"] += c
        counts["total"] = total
        return counts

    def update_feedback_status(self, feedback_id: int, status: str) -> Optional[Dict[str, Any]]:
        norm_status = str(status or "").strip().lower()
        if norm_status not in VALID_FEEDBACK_STATUSES:
            raise FeedbackValidationError(
                f"Invalid feedback status '{status}'. Expected one of: {', '.join(sorted(VALID_FEEDBACK_STATUSES))}."
            )
        try:
            fid = int(feedback_id)
        except (TypeError, ValueError):
            raise FeedbackValidationError("Invalid feedback ID.")

        with write_tx(self.db_path) as conn:
            existing = conn.execute(
                "SELECT id FROM pilot_feedback WHERE id = ?",
                (fid,),
            ).fetchone()
            if not existing:
                return None
            conn.execute(
                "UPDATE pilot_feedback SET status = ? WHERE id = ?",
                (norm_status, fid),
            )
            row = conn.execute(
                "SELECT id, category, message, contact_email, user_id, airport_icao, "
                "page_context, ip, created_at, emailed, status "
                "FROM pilot_feedback WHERE id = ?",
                (fid,),
            ).fetchone()
        return self._row_to_dict(row) if row else None

    def delete_feedback(self, feedback_id: int) -> bool:
        try:
            fid = int(feedback_id)
        except (TypeError, ValueError):
            return False
        with write_tx(self.db_path) as conn:
            cur = conn.execute("DELETE FROM pilot_feedback WHERE id = ?", (fid,))
            return bool(cur.rowcount and cur.rowcount > 0)
