"""
aerofuel/gunicorn_logger.py
Gunicorn logger subclass that redacts single-use FBO update path bearer tokens
and sensitive query string values from stdout/stderr access logs.
"""

from __future__ import annotations

import re
from urllib.parse import parse_qsl, urlencode

_FBO_UPDATE_TOKEN_RE = re.compile(r"(/fbo/update/+)[^/\s?#]+", flags=re.IGNORECASE)
_SENSITIVE_QS_KEYS = frozenset({"token", "code", "password", "secret", "key"})

try:
    from gunicorn import glogging as _glogging

    _BaseGunicornLogger = _glogging.Logger
except ImportError:  # pragma: no cover - gunicorn is installed in production/venv

    class _BaseGunicornLogger:  # type: ignore[no-redef]
        """Minimal fallback base when gunicorn is not installed in the active interpreter."""

        def __init__(self, cfg=None):
            self.cfg = cfg

        def atoms(self, resp, req, environ, request_time):
            method = environ.get("REQUEST_METHOD", "")
            path = environ.get("PATH_INFO", "")
            qs = environ.get("QUERY_STRING", "")
            raw_uri = environ.get("RAW_URI") or (f"{path}?{qs}" if qs else path)
            proto = environ.get("SERVER_PROTOCOL", "HTTP/1.1")
            return {
                "U": path,
                "q": qs,
                "r": f"{method} {raw_uri} {proto}".strip(),
                "f": environ.get("HTTP_REFERER", "-"),
            }


def redact_request_path(path: str) -> str:
    """Replace single-use /fbo/update/<token> path segments with [REDACTED]."""
    if not path:
        return ""
    return _FBO_UPDATE_TOKEN_RE.sub(r"\1[REDACTED]", str(path))


def redact_query_string(raw_qs: str) -> str:
    """Redact sensitive query parameter values and any embedded FBO update tokens."""
    if not raw_qs:
        return ""
    text = str(raw_qs)
    has_leading_q = text.startswith("?")
    body = text[1:] if has_leading_q else text
    if not body:
        return ""
    try:
        pairs = parse_qsl(body, keep_blank_values=True)
    except Exception:
        return "?[REDACTED]" if has_leading_q else "[REDACTED]"
    redacted = [
        (
            redact_request_path(k),
            "REDACTED" if k.strip().lower() in _SENSITIVE_QS_KEYS else redact_request_path(v),
        )
        for k, v in pairs
    ]
    encoded = urlencode(redacted, safe="/[]")
    if not encoded:
        return ""
    return f"?{encoded}" if has_leading_q else encoded


def redact_uri(uri: str) -> str:
    """Redact FBO update path tokens and sensitive query params in a URI or URL."""
    if not uri:
        return ""
    text = str(uri)
    if "?" not in text:
        return redact_request_path(text)
    path_part, qs_part = text.split("?", 1)
    frag_part = ""
    if "#" in qs_part:
        qs_part, frag_part = qs_part.split("#", 1)
        frag_part = "#" + redact_request_path(frag_part)
    redacted_path = redact_request_path(path_part)
    redacted_qs = redact_query_string(qs_part)
    return f"{redacted_path}?{redacted_qs}{frag_part}" if redacted_qs else f"{redacted_path}{frag_part}"


def redact_request_line(req_line: str) -> str:
    """Redact path bearer tokens and sensitive query params in an HTTP request line ('r' atom)."""
    if not req_line:
        return ""
    text = str(req_line)
    parts = text.split(" ")
    if len(parts) >= 3 and parts[-1].upper().startswith("HTTP/"):
        uri = " ".join(parts[1:-1])
        return f"{parts[0]} {redact_uri(uri)} {parts[-1]}"
    if len(parts) >= 2:
        uri = " ".join(parts[1:])
        return f"{parts[0]} {redact_uri(uri)}"
    return redact_uri(text)


def redact_access_atoms(atoms: dict) -> dict:
    """Return a copy of Gunicorn access-log atoms with bearer path tokens and sensitive query params redacted."""
    if not isinstance(atoms, dict):
        return atoms
    out = dict(atoms)
    if isinstance(out.get("U"), str):
        out["U"] = redact_request_path(out["U"])
    if isinstance(out.get("q"), str):
        out["q"] = redact_query_string(out["q"])
    if isinstance(out.get("r"), str):
        out["r"] = redact_request_line(out["r"])
    if isinstance(out.get("f"), str) and out["f"] != "-":
        out["f"] = redact_uri(out["f"])
    if isinstance(out.get("{referer}i"), str) and out["{referer}i"] != "-":
        out["{referer}i"] = redact_uri(out["{referer}i"])
    return out


class RedactingGunicornLogger(_BaseGunicornLogger):
    """Gunicorn logger that redacts single-use FBO update path tokens and sensitive query params."""

    def atoms(self, resp, req, environ, request_time):
        base_atoms = super().atoms(resp, req, environ, request_time)
        return redact_access_atoms(base_atoms)
