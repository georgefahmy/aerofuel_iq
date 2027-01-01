#!/usr/bin/env python3
"""
turnstile.py
Server-side Cloudflare Turnstile verification for AvGas Map.
Uses Python stdlib only (urllib.request / urllib.parse / json / ssl).
Fails closed whenever Turnstile is enabled via environment configuration.
"""

from __future__ import annotations

import json
import logging
import os
import ssl
import urllib.parse
import urllib.request
from typing import Any, Optional, Tuple

from flask import jsonify, request

logger = logging.getLogger(__name__)

TURNSTILE_SITEVERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
MAX_TURNSTILE_TOKEN_LENGTH = 2048
MAX_SITEVERIFY_RESPONSE_BYTES = 65536
TURNSTILE_ERROR_MESSAGE = "Human verification failed. Please complete the check and try again."
TURNSTILE_MISSING_TOKEN_MESSAGE = "Human verification failed. Please refresh the page and try again."


def get_turnstile_site_key() -> str:
    """Return configured Cloudflare Turnstile public site key (empty string if unset)."""
    return (os.environ.get("TURNSTILE_SITE_KEY") or "").strip()


def get_turnstile_secret() -> str:
    """Return configured Cloudflare Turnstile secret key (empty string if unset)."""
    return (os.environ.get("TURNSTILE_SECRET") or "").strip()


def get_turnstile_hostnames() -> set[str]:
    """Return set of lowercased, stripped allowed Turnstile hostnames from TURNSTILE_HOSTNAMES."""
    raw = os.environ.get("TURNSTILE_HOSTNAMES") or ""
    out: set[str] = set()
    for part in raw.split(","):
        host = part.strip().lower()
        if host:
            out.add(host)
    return out


def is_turnstile_enabled() -> bool:
    """Return True if Turnstile verification is enabled or explicitly required."""
    if get_turnstile_secret() or get_turnstile_site_key():
        return True
    required_raw = (os.environ.get("TURNSTILE_REQUIRED") or "").strip().lower()
    return required_raw in ("1", "true", "yes")


def _get_verified_ssl_context() -> ssl.SSLContext:
    """Build a strictly verified TLS SSLContext (CERT_REQUIRED + check_hostname)."""
    env_cafile = (os.environ.get("SSL_CERT_FILE") or "").strip()
    if env_cafile and os.path.isfile(env_cafile):
        return ssl.create_default_context(cafile=env_cafile)

    try:
        import certifi

        ca_path = certifi.where()
        if ca_path and os.path.isfile(ca_path):
            return ssl.create_default_context(cafile=ca_path)
    except Exception:
        pass

    ctx = ssl.create_default_context()
    try:
        if ctx.cert_store_stats().get("x509_ca", 0) > 0:
            return ctx
    except Exception:
        return ctx

    for fallback_ca in (
        "/etc/ssl/cert.pem",
        "/etc/ssl/certs/ca-certificates.crt",
        "/etc/pki/tls/certs/ca-bundle.crt",
    ):
        if os.path.isfile(fallback_ca):
            return ssl.create_default_context(cafile=fallback_ca)
    return ctx


def verify_turnstile_token(
    token: Optional[str],
    expected_action: str,
    remote_ip: Optional[str] = None,
    timeout: float = 10.0,
) -> Tuple[bool, str]:
    """Verify a Cloudflare Turnstile token against siteverify.

    Returns (True, "disabled") when Turnstile is not enabled in the environment.
    When enabled, fails closed on missing config, malformed/oversized tokens,
    network/HTTP/JSON errors, unsuccessful verification, action mismatch, or
    hostname mismatch. Never logs TURNSTILE_SECRET or the raw token.
    """
    if not is_turnstile_enabled():
        return (True, "disabled")

    secret = get_turnstile_secret()
    if not secret:
        logger.warning("Turnstile verification failed: missing TURNSTILE_SECRET")
        return (False, "missing_secret")

    expected_hostnames = get_turnstile_hostnames()
    if not expected_hostnames:
        logger.warning("Turnstile verification failed: missing TURNSTILE_HOSTNAMES")
        return (False, "missing_hostnames")

    clean_action = (expected_action or "").strip()
    if not clean_action:
        logger.warning("Turnstile verification failed: missing expected_action")
        return (False, "missing_expected_action")

    if not isinstance(token, str):
        return (False, "missing_token")
    clean_token = token.strip()
    if not clean_token:
        return (False, "missing_token")
    if len(clean_token) > MAX_TURNSTILE_TOKEN_LENGTH:
        return (False, "token_too_long")

    form_fields = {
        "secret": secret,
        "response": clean_token,
    }
    clean_ip = (remote_ip or "").strip() if isinstance(remote_ip, str) else ""
    if clean_ip and clean_ip.lower() != "unknown":
        form_fields["remoteip"] = clean_ip

    body_bytes = urllib.parse.urlencode(form_fields).encode("utf-8")
    req = urllib.request.Request(
        TURNSTILE_SITEVERIFY_URL,
        data=body_bytes,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_get_verified_ssl_context()) as resp:
            status_code = getattr(resp, "status", None)
            if status_code is None and hasattr(resp, "getcode"):
                status_code = resp.getcode()
            if status_code is not None and int(status_code) != 200:
                logger.warning("Turnstile siteverify returned HTTP %s", status_code)
                return (False, "siteverify_error")
            raw = resp.read(MAX_SITEVERIFY_RESPONSE_BYTES + 1)
            if len(raw) > MAX_SITEVERIFY_RESPONSE_BYTES:
                logger.warning("Turnstile siteverify response exceeded size limit")
                return (False, "siteverify_error")
        result = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        logger.warning("Turnstile siteverify error (%s)", type(exc).__name__)
        return (False, "siteverify_error")

    if not isinstance(result, dict):
        logger.warning("Turnstile siteverify returned non-object JSON")
        return (False, "siteverify_error")

    if result.get("success") is not True:
        raw_codes = result.get("error-codes")
        safe_codes = (
            [str(code) for code in raw_codes if isinstance(code, str)][:5]
            if isinstance(raw_codes, list)
            else []
        )
        logger.warning(
            "Turnstile verification failed for action=%s codes=%s",
            clean_action,
            safe_codes,
        )
        if "timeout-or-duplicate" in safe_codes:
            return (False, "timeout_or_duplicate")
        return (False, "verification_failed")

    actual_action = result.get("action")
    if actual_action != clean_action:
        logger.warning(
            "Turnstile action mismatch: expected=%s actual=%r",
            clean_action,
            actual_action,
        )
        return (False, "action_mismatch")

    actual_hostname = str(result.get("hostname") or "").strip().lower()
    if actual_hostname not in expected_hostnames:
        logger.warning("Turnstile hostname mismatch: actual=%r", actual_hostname)
        return (False, "hostname_mismatch")

    return (True, "ok")


def _extract_turnstile_token(payload: Any) -> Any:
    """Extract cf-turnstile-response / cf_turnstile_response from JSON payload or request.form."""
    if isinstance(payload, dict):
        if "cf-turnstile-response" in payload and payload["cf-turnstile-response"] is not None:
            return payload["cf-turnstile-response"]
        if "cf_turnstile_response" in payload and payload["cf_turnstile_response"] is not None:
            return payload["cf_turnstile_response"]
    try:
        form_tok = request.form.get("cf-turnstile-response")
        if form_tok is None:
            form_tok = request.form.get("cf_turnstile_response")
        if form_tok is not None:
            return form_tok
    except RuntimeError:
        pass
    return None


def require_turnstile_for_request_with_reason(
    payload: Any,
    expected_action: str,
    remote_ip: Optional[str] = None,
) -> Tuple[bool, str, Optional[Tuple[Any, int]]]:
    """Check Turnstile for a Flask request payload and also return the verification reason.

    Returns (True, reason, None) on pass (e.g. "ok" or "disabled").
    Returns (False, reason, (json_response, 403)) on failure, returning a stale-tab
    friendly refresh message when reason == "missing_token".
    """
    token = _extract_turnstile_token(payload)
    ok, reason = verify_turnstile_token(
        token,
        expected_action=expected_action,
        remote_ip=remote_ip,
    )
    if ok:
        return (True, reason, None)
    message = (
        TURNSTILE_MISSING_TOKEN_MESSAGE
        if reason == "missing_token"
        else TURNSTILE_ERROR_MESSAGE
    )
    return (
        False,
        reason,
        (
            jsonify(
                {
                    "status": "error",
                    "message": message,
                    "code": "turnstile_failed",
                }
            ),
            403,
        ),
    )


def require_turnstile_for_request(
    payload: Any,
    expected_action: str,
    remote_ip: Optional[str] = None,
) -> Tuple[bool, Optional[Tuple[Any, int]]]:
    """Check Turnstile for a Flask request payload.

    Returns (True, None) on pass (or when Turnstile is disabled).
    Returns (False, (json_response, 403)) on failure.
    """
    ok, _reason, err_resp = require_turnstile_for_request_with_reason(
        payload,
        expected_action=expected_action,
        remote_ip=remote_ip,
    )
    return (ok, err_resp)
