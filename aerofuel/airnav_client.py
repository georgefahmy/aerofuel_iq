#!/usr/bin/env python3
"""
airnav_client.py
Robust AirNav scraper, parser, and caching client for AvGas Map.
Parses retail FBO fuel pricing (100LL SS/FS, UL94, 100UL, 100R, Mogas, Jet-A)
from AirNav (https://www.airnav.com/airport/{ICAO}).
Provides caching with TTL and polite request throttling.
"""

from __future__ import annotations

import gzip
import html
import json
import logging
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser

logger = logging.getLogger(__name__)
_STDLIB_URLOPEN = urllib.request.urlopen

MAX_HTTP_TEXT_BYTES = 10 * 1024 * 1024  # 10 MB compressed/raw HTML cap
MAX_DECOMPRESSED_TEXT_BYTES = 50 * 1024 * 1024  # 50 MB decompressed HTML cap

try:
    from .airnav_guard import (
        AirNavGuard,
        AirNavGuardBlocked,
        AirNavUpstreamStatusError,
        DEFAULT_CACHE_TTL,
        DEFAULT_MIN_REQUEST_DELAY,
        DEFAULT_NEGATIVE_CACHE_TTL,
        DEFAULT_REFRESH_COOLDOWN,
        parse_retry_after,
    )
    from .db import connect_db, get_default_db_path, init_cache_tables, write_tx
    from .price_intelligence import record_snapshot_in_tx
except ImportError:
    from airnav_guard import (
        AirNavGuard,
        AirNavGuardBlocked,
        AirNavUpstreamStatusError,
        DEFAULT_CACHE_TTL,
        DEFAULT_MIN_REQUEST_DELAY,
        DEFAULT_NEGATIVE_CACHE_TTL,
        DEFAULT_REFRESH_COOLDOWN,
        parse_retry_after,
    )
    from db import connect_db, get_default_db_path, init_cache_tables, write_tx
    from price_intelligence import record_snapshot_in_tx

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36 "
    "(AvGas-Map/2.7; +https://avgas-map.com)"
)

DEFAULT_REQUEST_DELAY = DEFAULT_MIN_REQUEST_DELAY  # 2.0s default polite delay

NON_FBO_SLUGS = {
    'update-fuel', 'reportlinks', 'comment', 'link', 'subscribe',
    'ratings', 'submitphoto', 'comments', 'weather', 'charts',
    'notams', 'contacts', 'links', 'feed'
}

MIN_VALID_FUEL_PRICE = 2.25
MAX_VALID_FUEL_PRICE = 22.0

BOGUS_FBO_NAME_SUBSTRINGS = (
    "fbo, fuel providers",
    "aircraft ground support",
    "fuel providers",
    "aviation fuel",
    "fuel prices",
)
BOGUS_FBO_EXACT_NAMES = {"fbo", "fuel", "airport fuel facility"}
GENERIC_FALLBACK_FBO_NAMES = frozenset({
    "airport fuel facility",
    "airport fuel island",
    "local fuel",
    "self-serve island",
})


def _is_bogus_fbo_name(name: str) -> bool:
    clean = (name or "").strip().lower()
    if not clean:
        return True
    if clean in BOGUS_FBO_EXACT_NAMES:
        return True
    return any(sub in clean for sub in BOGUS_FBO_NAME_SUBSTRINGS)


def _clean_fbo_phone(raw_phone) -> str:
    val = str(raw_phone or "").strip()
    if not val or val.upper() in ("N/A", "NONE", "UNKNOWN", "-"):
        return ""
    return val


def validate_allowed_https_url(url: str, allowed_hosts) -> str:
    """
    Strictly validate that `url` uses https://, has no embedded credentials or control chars,
    uses the default HTTPS port (None or 443), and targets an exact host in `allowed_hosts`.
    Raises ValueError on any violation.
    """
    if not isinstance(url, str) or not url.strip():
        raise ValueError("Upstream URL must be a non-empty string.")
    if any(ch in url for ch in ("\r", "\n", "\x00")):
        raise ValueError("Upstream URL contains illegal control characters.")
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.lower() != "https":
        raise ValueError(f"Disallowed upstream URL scheme: {parsed.scheme!r}")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Upstream URL must not contain credentials.")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Upstream URL has invalid port.") from exc
    if port not in (None, 443):
        raise ValueError(f"Disallowed upstream URL port: {port}")
    host = (parsed.hostname or "").lower()
    allowed_set = {str(h).strip().lower() for h in allowed_hosts if h}
    if not host or host not in allowed_set:
        raise ValueError(f"Disallowed upstream URL host: {host!r}")
    return url


class _AllowlistedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """HTTP redirect handler that rejects any redirect leaving the allowed HTTPS hosts."""

    def __init__(self, allowed_hosts):
        super().__init__()
        self.allowed_hosts = frozenset(str(h).strip().lower() for h in allowed_hosts if h)

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        validate_allowed_https_url(resolved, self.allowed_hosts)
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _read_response_bounded(response, max_bytes: int, chunk_size: int = 65536) -> bytes:
    """Read bytes from a urllib response stream while enforcing a strict maximum byte limit."""
    headers = getattr(response, "headers", None)
    if headers is not None:
        try:
            cl = headers.get("Content-Length")
            if cl is not None and int(str(cl).strip()) > max_bytes:
                raise ValueError(f"Upstream response exceeds max allowed size ({max_bytes} bytes).")
        except ValueError as ve:
            if "max allowed size" in str(ve):
                raise
        except Exception:
            pass

    chunks = []
    total = 0
    while True:
        try:
            chunk = response.read(chunk_size)
        except TypeError:
            # Support minimal unit-test response doubles whose read() accepts no size argument
            chunk = response.read()
            if chunk and len(chunk) > max_bytes:
                raise ValueError(f"Upstream response exceeds max allowed size ({max_bytes} bytes).")
            return chunk or b""
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise ValueError(f"Upstream response exceeds max allowed size ({max_bytes} bytes).")
        chunks.append(chunk)
    return b"".join(chunks)


def _read_http_text(response, max_bytes: int = MAX_HTTP_TEXT_BYTES) -> str:
    """Read HTTP response bytes with a byte cap, decompressing gzip safely if needed, and decode as UTF-8."""
    raw_bytes = _read_response_bounded(response, max_bytes=max_bytes)
    if not raw_bytes:
        return ""
    headers = getattr(response, "headers", None)
    encoding = ""
    if headers is not None:
        try:
            encoding = (headers.get("Content-Encoding") or "").lower()
        except Exception:
            encoding = ""
    if "gzip" in encoding or raw_bytes[:2] == b"\x1f\x8b":
        try:
            import io
            with gzip.GzipFile(fileobj=io.BytesIO(raw_bytes)) as gz:
                decompressed = gz.read(MAX_DECOMPRESSED_TEXT_BYTES + 1)
                if len(decompressed) > MAX_DECOMPRESSED_TEXT_BYTES:
                    raise ValueError("Decompressed HTTP response exceeds maximum allowed size.")
                raw_bytes = decompressed
        except ValueError:
            raise
        except Exception:
            pass
    return raw_bytes.decode("utf-8", errors="ignore")


_SYSTEM_CA_BUNDLE_CANDIDATES = (
    "/etc/ssl/cert.pem",                   # macOS / Alpine / OpenBSD
    "/etc/ssl/certs/ca-certificates.crt",  # Debian / Ubuntu / Docker python:slim
    "/etc/pki/tls/certs/ca-bundle.crt",    # RHEL / Fedora / CentOS
    "/opt/homebrew/etc/openssl@3/cert.pem",
    "/usr/local/etc/openssl@3/cert.pem",
)


def _get_ssl_context(verify=True):
    """
    Build an SSLContext using verified CA roots when verify=True:
    1. Honor explicit SSL_CERT_FILE if set.
    2. Use certifi.where() when certifi is installed.
    3. Use Python's default SSL context if its trust store actually loaded CA certs.
    4. Fall back to standard OS CA bundle paths (e.g. /etc/ssl/cert.pem on macOS,
       /etc/ssl/certs/ca-certificates.crt on Linux) so macOS python.org Framework
       builds without certifi still verify TLS strictly against OS root CAs.
    Only returns an unverified SSLContext when verify=False is explicitly requested.
    """
    if not verify:
        if hasattr(ssl, "_create_unverified_context"):
            return ssl._create_unverified_context()
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx

    env_cafile = os.environ.get("SSL_CERT_FILE", "").strip()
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
        if int(ctx.cert_store_stats().get("x509_ca", 0)) > 0:
            return ctx
    except Exception:
        pass

    for candidate in _SYSTEM_CA_BUNDLE_CANDIDATES:
        if os.path.isfile(candidate):
            try:
                ctx.load_verify_locations(cafile=candidate)
                if int(ctx.cert_store_stats().get("x509_ca", 0)) > 0:
                    return ctx
            except Exception:
                continue

    return ctx


def _urlopen_with_ssl_fallback(req, timeout=15, allowed_hosts=None):
    """
    Execute an outbound HTTPS request with verified TLS by default (using certifi CA bundle).
    Fails closed on TLS/certificate errors unless AIRNAV_SSL_VERIFY=0 is explicitly set.
    When `allowed_hosts` is provided, enforces exact HTTPS host allowlisting on both the
    initial URL and any HTTP redirects.
    """
    req_url = req.full_url if isinstance(req, urllib.request.Request) else str(req)
    if allowed_hosts is not None:
        validate_allowed_https_url(req_url, allowed_hosts)

    verify_ssl = os.environ.get("AIRNAV_SSL_VERIFY", "1").strip().lower() not in ("0", "false", "no")
    ctx = _get_ssl_context(verify=verify_ssl)

    if allowed_hosts is not None and urllib.request.urlopen is _STDLIB_URLOPEN:
        opener = urllib.request.build_opener(
            _AllowlistedRedirectHandler(allowed_hosts),
            urllib.request.HTTPSHandler(context=ctx),
        )
        resp = opener.open(req, timeout=timeout)
    else:
        try:
            resp = urllib.request.urlopen(req, timeout=timeout, context=ctx)
        except TypeError as te:
            # Support unit-test mocks of urlopen() that do not accept a `context` keyword argument
            if "context" in str(te):
                resp = urllib.request.urlopen(req, timeout=timeout)
            else:
                raise

    if allowed_hosts is not None and resp is not None:
        geturl_fn = getattr(resp, "geturl", None)
        if callable(geturl_fn):
            final_url = geturl_fn()
            if final_url:
                try:
                    validate_allowed_https_url(final_url, allowed_hosts)
                except Exception:
                    try:
                        resp.close()
                    except Exception:
                        pass
                    raise

    return resp


class AirNavHTMLStripper(HTMLParser):
    """Utility to strip tags and convert HTML table rows into structured cell lists."""
    def __init__(self):
        super().__init__()
        self.reset()
        self.strict = False
        self.convert_charrefs = True
        self.tables = []
        self._table_stack = []
        self._row_stack = []
        self._cell_stack = []

    @property
    def _current_table(self):
        return self._table_stack[-1] if self._table_stack else None

    @property
    def _current_row(self):
        return self._row_stack[-1] if self._row_stack else None

    @property
    def _current_cell(self):
        return self._cell_stack[-1] if self._cell_stack else None

    def handle_starttag(self, tag, attrs):
        t = tag.lower()
        if t == 'table':
            new_table = []
            self.tables.append(new_table)
            self._table_stack.append(new_table)
        elif t == 'tr':
            if self._table_stack:
                # Close any unclosed cells or rows for current table depth
                while len(self._row_stack) >= len(self._table_stack):
                    if len(self._cell_stack) >= len(self._row_stack):
                        self._cell_stack.pop()
                    self._row_stack.pop()
                new_row = []
                self._table_stack[-1].append(new_row)
                self._row_stack.append(new_row)
        elif t in ('td', 'th'):
            if self._table_stack:
                # If no active row in current table, automatically create one (browser-like auto tr)
                if len(self._row_stack) < len(self._table_stack):
                    new_row = []
                    self._table_stack[-1].append(new_row)
                    self._row_stack.append(new_row)

                while len(self._cell_stack) >= len(self._row_stack):
                    self._cell_stack.pop()
                new_cell = []
                self._row_stack[-1].append(new_cell)
                self._cell_stack.append(new_cell)

                # Check colspan attribute
                colspan = 1
                for attr_k, attr_v in attrs:
                    if attr_k.lower() == 'colspan' and attr_v:
                        try:
                            colspan = int(attr_v)
                        except (ValueError, TypeError):
                            colspan = 1
                if colspan > 1:
                    for _ in range(colspan - 1):
                        self._row_stack[-1].append([])
        elif t in ('br', 'p', 'div'):
            if self._cell_stack:
                for c in self._cell_stack:
                    c.append(' ')
        elif t == 'a':
            if self._cell_stack:
                for attr_k, attr_v in attrs:
                    if attr_k.lower() == 'href' and attr_v:
                        for c in self._cell_stack:
                            c.append(f' <a href="{attr_v}"> ')
        elif t == 'img':
            if self._cell_stack:
                alt_text = None
                for attr_k, attr_v in attrs:
                    if attr_k.lower() == 'alt' and attr_v and attr_v.strip():
                        alt_text = attr_v.strip()
                        break
                if not alt_text:
                    for attr_k, attr_v in attrs:
                        if attr_k.lower() == 'title' and attr_v and attr_v.strip():
                            alt_text = attr_v.strip()
                            break
                if alt_text:
                    for c in self._cell_stack:
                        c.append(f' {alt_text} ')

    def handle_endtag(self, tag):
        t = tag.lower()
        if t == 'table':
            if self._table_stack:
                self._table_stack.pop()
            if self._row_stack and len(self._row_stack) > len(self._table_stack):
                self._row_stack.pop()
            if self._cell_stack and len(self._cell_stack) > len(self._row_stack):
                self._cell_stack.pop()
        elif t == 'tr':
            if self._cell_stack and len(self._cell_stack) >= len(self._row_stack):
                self._cell_stack.pop()
            if self._row_stack:
                self._row_stack.pop()
        elif t in ('td', 'th'):
            if self._cell_stack and len(self._cell_stack) >= len(self._row_stack):
                self._cell_stack.pop()
        elif t in ('p', 'div'):
            if self._cell_stack:
                for c in self._cell_stack:
                    c.append(' ')
        elif t == 'a':
            if self._cell_stack:
                for c in self._cell_stack:
                    c.append(' </a> ')

    def handle_data(self, data):
        if self._cell_stack:
            for c in self._cell_stack:
                c.append(data)


def clean_text(text):
    """Normalize whitespace, strip embedded HTML tags, and unescape entities."""
    if not text:
        return ""
    text = html.unescape(text)
    text = re.sub(r'<[^>]+>', ' ', text)
    text = re.sub(r'\s+', ' ', text)
    return text.strip()


def normalize_fuel_type(raw_type):
    """
    Standardize raw fuel string to canonical aviation grade:
    - '100LL', '94UL', '100UL', '100R', 'Mogas', 'SAF', 'Jet-A'
    """
    if not raw_type:
        return None
    raw_lower = str(raw_type).lower().strip()

    # Sustainable Aviation Fuel (SAF)
    if 'saf' in raw_lower or 'sustainable aviation' in raw_lower:
        return 'SAF'

    # Jet-A / Turbine
    if 'jet' in raw_lower or 'turbine' in raw_lower:
        return 'Jet-A'

    # Unleaded / Alternative fuels
    if '94ul' in raw_lower or 'ul94' in raw_lower or '94 ul' in raw_lower or 'ul 94' in raw_lower or 'ul_94' in raw_lower or ('94' in raw_lower and ('unleaded' in raw_lower or 'octane' in raw_lower or 'ul' in raw_lower)):
        return '94UL'
    if '100ul' in raw_lower or 'ul100' in raw_lower or 'g100ul' in raw_lower or '100 ul' in raw_lower or 'ul_100' in raw_lower or ('100' in raw_lower and ('unleaded' in raw_lower or 'ul' in raw_lower) and 'll' not in raw_lower):
        return '100UL'
    if '100r' in raw_lower or 'r100' in raw_lower or 'swift 100r' in raw_lower or '100r swift' in raw_lower or 'swift fuel' in raw_lower or '100_r' in raw_lower:
        return '100R'
    if 'mogas' in raw_lower or 'autogas' in raw_lower or 'auto gas' in raw_lower or 'auto_gas' in raw_lower or 'auto fuel' in raw_lower or 'auto_fuel' in raw_lower or 'ethanol-free' in raw_lower or 'ethanol_free' in raw_lower or 'mo-gas' in raw_lower:
        return 'Mogas'

    # 100LL / Standard Avgas
    if ('100ll' in raw_lower or '100-ll' in raw_lower or '100_ll' in raw_lower or '100 ll' in raw_lower or
            'avgas' in raw_lower or 'low lead' in raw_lower or 'lowlead' in raw_lower or 'blue' in raw_lower or
            raw_lower.startswith('ll') or '_ll' in raw_lower or 'll_' in raw_lower):
        return '100LL'

    return None


def normalize_service_type(raw_service, default="Self-Serve"):
    """
    Standardize raw service string to 'Self-Serve' or 'Full-Serve'.
    """
    if not raw_service:
        return default
    raw_lower = str(raw_service).lower().replace('_', ' ').replace('-', ' ').strip()
    if re.search(r'\b(full|fs|truck|assisted|line|full service|full serve)\b', raw_lower) or raw_lower.startswith('full') or 'full' in raw_lower or 'assisted' in raw_lower or 'truck' in raw_lower:
        return "Full-Serve"
    if re.search(r'\b(self|ss|island|24/7|card|kiosk|self service|self serve|24 hr|24 hour)\b', raw_lower) or raw_lower.startswith('self') or 'self' in raw_lower or 'island' in raw_lower:
        return "Self-Serve"
    return default


def parse_price_val(raw_price):
    """Extract float fuel price from strings like '$6.15', '6.15/gal', '$5.999', '$6.5'."""
    if raw_price is None:
        return None
    if isinstance(raw_price, (int, float)):
        if MIN_VALID_FUEL_PRICE <= raw_price <= MAX_VALID_FUEL_PRICE:
            return round(float(raw_price), 2)
        return None

    price_str = str(raw_price).strip()
    # Reject explicit negative prices like "$-5.00" or "-5.00"
    if re.search(r'-\s*\$?[0-9]', price_str):
        return None

    match = re.search(r'\$?\s*([0-9]+(?:\.[0-9]{1,3})?)', price_str)
    if match:
        try:
            val = float(match.group(1))
            if MIN_VALID_FUEL_PRICE <= val <= MAX_VALID_FUEL_PRICE:
                return round(val, 2)
        except ValueError:
            pass
    return None


class AirNavClient:
    """
    Client for fetching and parsing aviation fuel rates from AirNav.com.
    Features:
    - Robust HTML table, matrix grid, and regex parsing for all FBOs and fuel grades
    - Multi-tier caching (memory + local file cache) with configurable TTL & stale fallback
    - Polite rate throttling between sequential requests
    """

    def __init__(
        self,
        cache_dir=None,
        cache_ttl=DEFAULT_CACHE_TTL,
        request_delay=DEFAULT_REQUEST_DELAY,
        user_agent=DEFAULT_USER_AGENT,
        negative_cache_ttl=DEFAULT_NEGATIVE_CACHE_TTL,
        refresh_cooldown=DEFAULT_REFRESH_COOLDOWN,
        guard=None,
        guard_db_path=None,
        db_path=None,
    ):
        self.base_url = "https://www.airnav.com"
        self.cache_ttl = cache_ttl
        self.negative_cache_ttl = negative_cache_ttl
        self.refresh_cooldown = refresh_cooldown
        self.request_delay = request_delay
        self.user_agent = user_agent
        self.last_request_time = 0.0

        if db_path is not None:
            self.db_path = os.path.abspath(db_path)
            self.cache_dir = cache_dir or os.path.dirname(self.db_path)
        elif cache_dir is not None:
            self.cache_dir = os.path.abspath(cache_dir)
            self.db_path = os.path.join(self.cache_dir, "aerofuel.db")
        else:
            self.db_path = get_default_db_path()
            self.cache_dir = os.path.dirname(self.db_path)

        init_cache_tables(self.db_path)

        if guard is not None:
            self.guard = guard
        else:
            self.guard = AirNavGuard(
                db_path=guard_db_path or self.db_path,
                min_request_delay=self.request_delay,
            )

        self._memory_cache = {}

    def _throttle(self):
        """Ensure minimum delay between consecutive network calls to AirNav."""
        now = time.time()
        elapsed = now - self.last_request_time
        if elapsed < self.request_delay:
            time.sleep(self.request_delay - elapsed)
        self.last_request_time = time.time()

    @staticmethod
    def _is_negative_record(data, cached_obj=None):
        if cached_obj and cached_obj.get("_negative"):
            return True
        if not isinstance(data, dict):
            return False
        return (not data.get("fbos")) and (data.get("best_price") is None) and bool(data.get("no_fuel_reported"))

    @staticmethod
    def _prioritized_best_price(fbos, fallback=None):
        """Return lowest 100LL price when sold, else lowest non-jet piston price."""
        ll_prices = []
        other_prices = []
        for fbo in fbos or []:
            if not isinstance(fbo, dict):
                continue
            for _fk, fobj in (fbo.get("fuels") or {}).items():
                if not isinstance(fobj, dict):
                    continue
                ftype = fobj.get("type")
                pval = fobj.get("price")
                if ftype in ("Jet-A", "SAF") or pval is None:
                    continue
                try:
                    pnum = float(pval)
                except (TypeError, ValueError):
                    continue
                if pnum <= 0:
                    continue
                if ftype == "100LL":
                    ll_prices.append(pnum)
                else:
                    other_prices.append(pnum)
        if ll_prices:
            return round(min(ll_prices), 2)
        if other_prices:
            return round(min(other_prices), 2)
        return fallback

    @classmethod
    def sanitize_airport_record(cls, data):
        """
        Clean a cached AirNav airport dict in place:
        - Drops implausible fuel prices (< $2.25 or > $22.00)
        - Clears invalid quote_date strings (e.g. '18/36')
        - Drops empty FBO cards and section-heading FBO names without fuels
        - Recomputes best_price, primary_fuel, and fuels_available
        Returns (cleaned_dict, was_modified, had_bogus_fuels_only).
        """
        if not isinstance(data, dict):
            return data, False, False

        orig_fbos = data.get("fbos") or []
        had_orig_fuels = any(
            isinstance(fbo, dict) and bool(fbo.get("fuels"))
            for fbo in orig_fbos
        )
        modified = False
        cleaned_fbos = []
        fuels_available_set = set()

        for fbo in orig_fbos:
            if not isinstance(fbo, dict):
                modified = True
                continue
            fbo_copy = dict(fbo)
            raw_name = str(fbo_copy.get("name") or "").strip()
            raw_fuels = fbo_copy.get("fuels") or {}
            clean_fuels = {}

            if isinstance(raw_fuels, dict):
                for fkey, fobj in raw_fuels.items():
                    if not isinstance(fobj, dict):
                        modified = True
                        continue
                    pval = fobj.get("price")
                    try:
                        pnum = float(pval)
                    except (TypeError, ValueError):
                        modified = True
                        continue
                    if not (MIN_VALID_FUEL_PRICE <= pnum <= MAX_VALID_FUEL_PRICE):
                        modified = True
                        continue
                    f_copy = dict(fobj)
                    f_copy["price"] = round(pnum, 2)
                    clean_fuels[fkey] = f_copy
                    if f_copy.get("type"):
                        fuels_available_set.add(f_copy["type"])

            # Drop empty FBO cards (non-fuel flight schools, headings, blank placeholders)
            if not clean_fuels:
                modified = True
                continue

            if _is_bogus_fbo_name(raw_name):
                if any(sub in raw_name.lower() for sub in BOGUS_FBO_NAME_SUBSTRINGS) or raw_name.lower() in {"fbo", "fuel"}:
                    fbo_copy["name"] = "Airport Fuel Island"
                    modified = True

            # Validate quote_date
            qdate = fbo_copy.get("quote_date")
            if qdate and not cls._is_valid_date_str(str(qdate)):
                fbo_copy["quote_date"] = None
                notes_val = str(fbo_copy.get("notes") or "")
                if notes_val:
                    parts = [p.strip() for p in notes_val.split("•") if p.strip() and not p.strip().lower().startswith("quote:")]
                    fbo_copy["notes"] = " • ".join(parts) if parts else "Retail FBO Fuel & Line Services"
                modified = True

            fbo_copy["fuels"] = clean_fuels
            cleaned_fbos.append(fbo_copy)

        if len(cleaned_fbos) != len(orig_fbos):
            modified = True

        had_bogus_fuels_only = bool(had_orig_fuels and not cleaned_fbos)

        if modified:
            cleaned = dict(data)
            cleaned["fbos"] = cleaned_fbos
            cleaned["fuels_available"] = sorted(list(fuels_available_set))
            cleaned["best_price"] = cls._prioritized_best_price(cleaned_fbos, None)
            if "100LL" in fuels_available_set:
                cleaned["primary_fuel"] = "100LL"
            elif cleaned["best_price"] is not None:
                piston_only = [f for f in cleaned["fuels_available"] if f not in ("Jet-A", "SAF")]
                cleaned["primary_fuel"] = piston_only[0] if piston_only else "None"
            else:
                cleaned["primary_fuel"] = "None"
            return cleaned, True, had_bogus_fuels_only

        return data, False, False

    @staticmethod
    def _strip_private_fbo_fields(fbos):
        """Return copies of FBO dicts with private contact fields (e.g. email) removed."""
        if not isinstance(fbos, list):
            return fbos
        cleaned = []
        for fbo in fbos:
            if isinstance(fbo, dict):
                cleaned.append({k: v for k, v in fbo.items() if str(k).lower() != "email"})
            else:
                cleaned.append(fbo)
        return cleaned

    def get_cache_entry(self, icao):
        """Retrieve cache metadata and data for an airport directly from SQLite."""
        clean_icao = re.sub(r"[^A-Z0-9]", "", (icao or "").upper().strip())
        if not clean_icao:
            return None
        now = time.time()
        conn = connect_db(self.db_path)
        try:
            row = conn.execute(
                "SELECT data_json, cached_at, is_negative FROM airnav_cache WHERE icao = ?",
                (clean_icao,),
            ).fetchone()
            if row is None:
                row = conn.execute(
                    "SELECT data_json, cached_at, is_negative FROM airnav_cache WHERE faa = ? LIMIT 1",
                    (clean_icao,),
                ).fetchone()
            if row is None and clean_icao.startswith("K") and len(clean_icao) == 4:
                row = conn.execute(
                    "SELECT data_json, cached_at, is_negative FROM airnav_cache WHERE icao = ? OR faa = ? LIMIT 1",
                    (clean_icao[1:], clean_icao[1:]),
                ).fetchone()
            elif row is None and len(clean_icao) == 3:
                row = conn.execute(
                    "SELECT data_json, cached_at, is_negative FROM airnav_cache WHERE icao = ? LIMIT 1",
                    ("K" + clean_icao,),
                ).fetchone()
        finally:
            conn.close()

        if row is None:
            return None

        try:
            data = json.loads(row[0])
            if not isinstance(data, dict):
                return None
            if isinstance(data.get("fbos"), list):
                data["fbos"] = self._strip_private_fbo_fields(data["fbos"])
            if isinstance(data.get("known_fbos"), list):
                data["known_fbos"] = self._strip_private_fbo_fields(data["known_fbos"])
            if data.get("fbos"):
                data["best_price"] = self._prioritized_best_price(data["fbos"], data.get("best_price"))
            cached_time = float(row[1] or 0)
            is_negative = bool(row[2]) or self._is_negative_record(data)
            ttl = self.negative_cache_ttl if is_negative else self.cache_ttl
            age = max(0.0, now - cached_time)
            return {
                "data": dict(data),
                "cached_at": cached_time,
                "is_expired": age >= ttl,
                "is_negative": is_negative,
                "age_seconds": age,
            }
        except Exception:
            return None

    def get_refresh_cooldown_remaining(self, icao) -> int:
        """Return remaining cooldown seconds before a public live refresh is allowed."""
        if self.refresh_cooldown <= 0:
            return 0
        entry = self.get_cache_entry(icao)
        if not entry:
            return 0
        rem = int(self.refresh_cooldown - entry["age_seconds"])
        return max(0, rem)

    def get_from_cache(self, icao, allow_expired=False):
        """Retrieve airport fuel data from SQLite cache."""
        entry = self.get_cache_entry(icao)
        if not entry:
            return None
        if allow_expired or not entry["is_expired"]:
            return entry["data"]
        return None

    def save_to_cache(self, icao, data, negative=None):
        clean_icao = re.sub(r"[^A-Z0-9]", "", (icao or "").upper().strip())
        if not clean_icao:
            return
        now = time.time()
        to_store = dict(data) if isinstance(data, dict) else {}
        if isinstance(to_store.get("fbos"), list):
            to_store["fbos"] = self._strip_private_fbo_fields(to_store["fbos"])
        if isinstance(to_store.get("known_fbos"), list):
            to_store["known_fbos"] = self._strip_private_fbo_fields(to_store["known_fbos"])
        if not to_store.get("fetched_at"):
            to_store["fetched_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
        if not to_store.get("last_updated"):
            to_store["last_updated"] = time.strftime("%Y-%m-%d", time.gmtime(now))

        if negative is None:
            is_negative = (not to_store.get("fbos")) and (to_store.get("best_price") is None)
        else:
            is_negative = bool(negative)

        if is_negative:
            to_store["no_fuel_reported"] = True

        faa = str(to_store.get("faa") or "").upper().strip()
        iata = str(to_store.get("iata") or "").upper().strip()
        best_price = to_store.get("best_price")
        primary_fuel = to_store.get("primary_fuel")
        fetched_at = to_store.get("fetched_at")
        last_updated = to_store.get("last_updated")
        data_json = json.dumps(to_store, separators=(",", ":"))

        with write_tx(self.db_path) as conn:
            conn.execute(
                "INSERT INTO airnav_cache "
                "(icao, faa, iata, cached_at, is_negative, best_price, primary_fuel, fetched_at, last_updated, data_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(icao) DO UPDATE SET "
                "faa = excluded.faa, "
                "iata = excluded.iata, "
                "cached_at = excluded.cached_at, "
                "is_negative = excluded.is_negative, "
                "best_price = excluded.best_price, "
                "primary_fuel = excluded.primary_fuel, "
                "fetched_at = excluded.fetched_at, "
                "last_updated = excluded.last_updated, "
                "data_json = excluded.data_json",
                (
                    clean_icao,
                    faa,
                    iata,
                    now,
                    1 if is_negative else 0,
                    best_price,
                    primary_fuel,
                    fetched_at,
                    last_updated,
                    data_json,
                ),
            )
            if is_negative:
                conn.execute(
                    "INSERT INTO warmer_no_fuel_flags (icao, flagged_at, reason) "
                    "VALUES (?, ?, 'no_fuel_reported') "
                    "ON CONFLICT(icao) DO UPDATE SET "
                    "flagged_at = excluded.flagged_at, reason = excluded.reason",
                    (clean_icao, now),
                )
            elif to_store.get("fbos") or best_price is not None:
                clear_keys = list({k for k in (clean_icao, faa, clean_icao[1:] if clean_icao.startswith("K") and len(clean_icao) == 4 else f"K{clean_icao}" if len(clean_icao) == 3 else "") if k})
                placeholders = ",".join("?" for _ in clear_keys)
                conn.execute(
                    f"DELETE FROM warmer_no_fuel_flags WHERE icao IN ({placeholders})",
                    tuple(clear_keys),
                )
                record_snapshot_in_tx(
                    conn=conn,
                    icao=clean_icao,
                    airport_data=to_store,
                    source="airnav",
                    recorded_at=now,
                    recorded_day=last_updated,
                )

    def set_cache_timestamp(self, icao, cached_at: float) -> None:
        """Update cached_at timestamp for an airport in SQLite."""
        clean_icao = re.sub(r"[^A-Z0-9]", "", (icao or "").upper().strip())
        if not clean_icao:
            return
        with write_tx(self.db_path) as conn:
            conn.execute(
                "UPDATE airnav_cache SET cached_at = ? WHERE icao = ? OR faa = ?",
                (float(cached_at), clean_icao, clean_icao),
            )

    def count_cached_airports(self) -> int:
        """Return total number of airports cached in SQLite."""
        conn = connect_db(self.db_path)
        try:
            row = conn.execute("SELECT COUNT(*) FROM airnav_cache").fetchone()
            return int(row[0]) if row else 0
        finally:
            conn.close()

    def get_latest_cache_timestamp(self) -> float:
        """Return the most recent cached_at epoch timestamp in SQLite."""
        conn = connect_db(self.db_path)
        try:
            row = conn.execute("SELECT COALESCE(MAX(cached_at), 0.0) FROM airnav_cache").fetchone()
            return float(row[0] or 0.0) if row else 0.0
        finally:
            conn.close()

    def load_all_cached_airports(self):
        """Return an ident->data dictionary for all cached airports in SQLite."""
        cache_map = {}
        conn = connect_db(self.db_path)
        try:
            rows = conn.execute("SELECT icao, faa, iata, data_json FROM airnav_cache").fetchall()
        finally:
            conn.close()

        for row_icao, row_faa, row_iata, raw_json in rows:
            try:
                data = json.loads(raw_json)
            except Exception:
                continue
            if not isinstance(data, dict):
                continue
            if isinstance(data.get("fbos"), list):
                data["fbos"] = self._strip_private_fbo_fields(data["fbos"])
            if isinstance(data.get("known_fbos"), list):
                data["known_fbos"] = self._strip_private_fbo_fields(data["known_fbos"])
            if data.get("fbos"):
                data["best_price"] = self._prioritized_best_price(data["fbos"], data.get("best_price"))
            icao = (data.get("icao") or row_icao or "").upper().strip()
            faa = (data.get("faa") or row_faa or "").upper().strip()
            iata = (data.get("iata") or row_iata or "").upper().strip()
            keys = set(filter(None, [row_icao, icao, faa, iata]))
            for k in list(keys):
                if k.startswith("K") and len(k) == 4:
                    keys.add(k[1:])
                elif len(k) == 3:
                    keys.add("K" + k)
            for k in keys:
                if k not in cache_map:
                    cache_map[k] = data
        return cache_map

    def clear_cache(self):
        """Clear in-memory and SQLite airport cache."""
        self._memory_cache.clear()
        with write_tx(self.db_path) as conn:
            conn.execute("DELETE FROM airnav_cache")

    def _build_request_headers(self, extra=None):
        headers = {
            "User-Agent": self.user_agent,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Accept-Encoding": "gzip",
        }
        if extra:
            headers.update(extra)
        return headers

    def fetch_airport_html(self, icao):
        """Fetch raw HTML from AirNav for the given ICAO code with guardrails."""
        clean_ident = icao.strip().upper()
        url = f"{self.base_url}/airport/{clean_ident}"

        self.guard.acquire_upstream_slot("airport", clean_ident, min_delay=self.request_delay)
        req = urllib.request.Request(url, headers=self._build_request_headers())

        try:
            with _urlopen_with_ssl_fallback(req, timeout=12, allowed_hosts=("www.airnav.com",)) as response:
                text = _read_http_text(response)
                self.guard.record_upstream_result("airport", clean_ident, 200, True)
                return text
        except urllib.error.HTTPError as e:
            retry_after = parse_retry_after(e.headers.get("Retry-After") if getattr(e, "headers", None) else None)
            self.guard.record_upstream_result("airport", clean_ident, e.code, False, retry_after=retry_after, error_msg=str(e))
            if e.code in (429, 403) or e.code >= 500:
                raise AirNavUpstreamStatusError(
                    f"AirNav returned HTTP {e.code} for {clean_ident}",
                    status_code=e.code,
                    retry_after=retry_after,
                ) from e
            if e.code == 404 and clean_ident.startswith('K') and len(clean_ident) in (4, 5):
                alt_ident = clean_ident[1:]
                alt_url = f"{self.base_url}/airport/{alt_ident}"
                self.guard.acquire_upstream_slot("airport", alt_ident, min_delay=self.request_delay)
                req_alt = urllib.request.Request(alt_url, headers=self._build_request_headers())
                try:
                    with _urlopen_with_ssl_fallback(req_alt, timeout=12, allowed_hosts=("www.airnav.com",)) as response:
                        text = _read_http_text(response)
                        self.guard.record_upstream_result("airport", alt_ident, 200, True)
                        return text
                except urllib.error.HTTPError as e2:
                    ra2 = parse_retry_after(e2.headers.get("Retry-After") if getattr(e2, "headers", None) else None)
                    self.guard.record_upstream_result("airport", alt_ident, e2.code, False, retry_after=ra2, error_msg=str(e2))
                    if e2.code in (429, 403) or e2.code >= 500:
                        raise AirNavUpstreamStatusError(
                            f"AirNav returned HTTP {e2.code} for {alt_ident}",
                            status_code=e2.code,
                            retry_after=ra2,
                        ) from e2
                    raise
                except AirNavGuardBlocked:
                    raise
                except Exception as e2:
                    self.guard.record_upstream_result("airport", alt_ident, None, False, error_msg=str(e2))
                    raise RuntimeError(f"Failed to fetch AirNav page for {icao}: {e2}") from e2
            raise
        except (AirNavGuardBlocked, AirNavUpstreamStatusError):
            raise
        except Exception as e:
            self.guard.record_upstream_result("airport", clean_ident, None, False, error_msg=str(e))
            raise RuntimeError(f"Failed to fetch AirNav page for {icao}: {e}") from e

    def parse_airport_fuel(self, html_content, icao=None):
        """
        Parse AirNav airport HTML content and extract all FBO fuel rates, contact info, and airport specs.
        Returns a standardized dictionary ready for AvGas Map.
        """
        if not html_content:
            return None

        html_str = html_content

        # 1. Basic Airport Metadata Extraction
        found_icao = icao
        if not found_icao:
            m_title = re.search(r'<title>AirNav:\s*([A-Z0-9]+)\s*-\s*([^<]+)</title>', html_str, re.IGNORECASE)
            if m_title:
                found_icao = m_title.group(1).upper()
            else:
                m_ident = re.search(r'FAA\s+Identifier:\s*</td>\s*<td[^>]*>([A-Z0-9]+)</td>', html_str, re.IGNORECASE)
                if m_ident:
                    found_icao = m_ident.group(1).upper()

        found_icao = (found_icao or "UNKNOWN").upper()

        # Airport Name
        name_match = re.search(r'<h1>([^<]+)</h1>', html_str, re.IGNORECASE)
        apt_name = clean_text(name_match.group(1)) if name_match else ""

        # CTAF / UNICOM
        ctaf_match = re.search(r'CTAF:\s*</td>\s*<td[^>]*>([0-9]{3}\.[0-9]{1,3})', html_str, re.IGNORECASE)
        ctaf_freq = float(ctaf_match.group(1)) if ctaf_match else None

        unicom_match = re.search(r'UNICOM:\s*</td>\s*<td[^>]*>([0-9]{3}\.[0-9]{1,3})', html_str, re.IGNORECASE)
        unicom_freq = float(unicom_match.group(1)) if unicom_match else None

        # 2. Extract FBO Sections
        fbos = []
        unpriced_known_candidates = []
        ll_prices = []
        piston_prices = []
        fuels_available_set = set()

        fbo_blocks = self._extract_fbo_blocks(html_str, found_icao)

        for block in fbo_blocks:
            fbo_obj = self._parse_single_fbo_block(block, found_icao)
            if fbo_obj and fbo_obj.get("fuels"):
                if _is_bogus_fbo_name(fbo_obj.get("name", "")) and any(
                    sub in fbo_obj["name"].lower() for sub in BOGUS_FBO_NAME_SUBSTRINGS
                ):
                    fbo_obj["name"] = "Airport Fuel Island"
                fbos.append(fbo_obj)
                for f_key, f_data in fbo_obj["fuels"].items():
                    if f_data.get("price"):
                        ftype = f_data.get("type")
                        fuels_available_set.add(ftype)
                        if ftype not in ("Jet-A", "SAF"):
                            piston_prices.append(f_data["price"])
                            if ftype == "100LL":
                                ll_prices.append(f_data["price"])
            elif fbo_obj:
                raw_name = str(fbo_obj.get("name") or "").strip()
                phone_clean = _clean_fbo_phone(fbo_obj.get("phone"))
                low_name = raw_name.lower()
                has_real_name = bool(
                    raw_name
                    and len(raw_name) >= 2
                    and not _is_bogus_fbo_name(raw_name)
                    and low_name not in GENERIC_FALLBACK_FBO_NAMES
                )
                if has_real_name:
                    unpriced_known_candidates.append((raw_name, phone_clean))
                elif phone_clean and not any(sub in low_name for sub in BOGUS_FBO_NAME_SUBSTRINGS):
                    unpriced_known_candidates.append((raw_name or "Airport Fuel Facility", phone_clean))

        # Fallback table scanning if structured FBO block extraction returned 0 fuels
        if not piston_prices:
            fallback_fuels, fallback_fbo = self._scan_fuel_tables_fallback(html_str)
            if fallback_fuels:
                fbos.append(fallback_fbo)
                for f_key, f_data in fallback_fuels.items():
                    if f_data.get("price"):
                        ftype = f_data.get("type")
                        fuels_available_set.add(ftype)
                        if ftype not in ("Jet-A", "SAF"):
                            piston_prices.append(f_data["price"])
                            if ftype == "100LL":
                                ll_prices.append(f_data["price"])

        priced_names_lower = {
            str(f.get("name") or "").strip().lower()
            for f in fbos
            if isinstance(f, dict) and str(f.get("name") or "").strip()
        }
        known_fbos = []
        known_by_key = {}
        for cand_name, cand_phone in unpriced_known_candidates:
            key = cand_name.strip().lower()
            if not key or key in priced_names_lower:
                continue
            existing = known_by_key.get(key)
            if existing is not None:
                if not existing["phone"] and cand_phone:
                    existing["phone"] = cand_phone
                continue
            entry = {
                "name": cand_name,
                "phone": cand_phone,
                "fuel_types": [],
                "notes": "",
            }
            known_by_key[key] = entry
            known_fbos.append(entry)

        best_pool = ll_prices or piston_prices
        best_price = min(best_pool) if best_pool else None
        if "100LL" in fuels_available_set:
            primary_fuel = "100LL"
        elif piston_prices:
            piston_only = [f for f in sorted(list(fuels_available_set)) if f not in ("Jet-A", "SAF")]
            primary_fuel = piston_only[0] if piston_only else "None"
        else:
            primary_fuel = "None"

        return {
            "icao": found_icao,
            "name": apt_name,
            "ctaf_freq": ctaf_freq,
            "unicom_freq": unicom_freq,
            "fbos": fbos,
            "known_fbos": known_fbos,
            "best_price": round(best_price, 2) if best_price else None,
            "primary_fuel": primary_fuel,
            "fuels_available": sorted(list(fuels_available_set)),
            "last_updated": time.strftime("%Y-%m-%d"),
            "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "source": "Live Fuel Feed"
        }

    def _extract_fbo_blocks(self, html_str, icao):
        """Split HTML into distinct FBO candidate blocks."""
        blocks = []
        if not html_str:
            return blocks

        # Match FBO anchor links /airport/{ICAO}/{SLUG} or /airport/{ALT_IDENT}/{SLUG}
        icao_alt = icao[1:] if icao.startswith('K') and len(icao) in (4, 5) else icao
        pat_icao = f"(?:{re.escape(icao)}|{re.escape(icao_alt)})"

        pattern = re.compile(
            r'<a\s+[^>]*href=["\'](?:https?://[^/]+)?/airport/' + pat_icao + r'/([A-Za-z0-9_\-]+)["\'][^>]*>([\s\S]*?)</a>',
            re.IGNORECASE
        )

        matches = []
        for m in pattern.finditer(html_str):
            slug = m.group(1).lower()
            if slug not in NON_FBO_SLUGS:
                matches.append(m)

        if matches:
            seen_slugs = set()
            unique_matches = []
            for m in matches:
                slug = m.group(1).lower()
                if slug not in seen_slugs:
                    seen_slugs.add(slug)
                    unique_matches.append(m)

            splits = [m.start() for m in unique_matches]
            splits.append(len(html_str))
            for i in range(len(splits) - 1):
                chunk = html_str[splits[i]:splits[i+1]]
                blocks.append(chunk)
        else:
            # Look for general FBO tables
            table_matches = re.findall(r'(<table[^>]*>.*?</table>)', html_str, re.IGNORECASE | re.DOTALL)
            for tm in table_matches:
                if any(k in tm.lower() for k in ('100ll', 'jet a', 'ul94', '100ul', '100r', 'mogas', 'fuel prices', 'self service', 'full service')):
                    blocks.append(tm)

        return blocks

    @staticmethod
    def _is_valid_date_str(val: str) -> bool:
        """Validate whether a string looks like a legitimate quote date rather than a runway or hours."""
        if not val or not isinstance(val, str):
            return False
        val = val.strip()
        if not val or val.lower() in ('jet-a', '100-ll', 'saf', 'avgas', '24/7', '24/7/365'):
            return False

        # Match DD-Mmm or DD-Mmm-YY(YY) (e.g. 23-Aug, 07-Oct-2026)
        m_dash = re.match(r'^([0-9]{1,2})-([A-Za-z]{3})(?:-([0-9]{2,4}))?$', val)
        if m_dash:
            day_str, month_str, _ = m_dash.groups()
            months = ('jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec')
            if month_str.lower() in months:
                try:
                    day = int(day_str)
                    return 1 <= day <= 31
                except ValueError:
                    return False
            return False

        # Match MM/DD/YYYY or M/D/YY (must have 3 parts including year)
        m_slash = re.match(r'^([0-9]{1,2})/([0-9]{1,2})/([0-9]{2,4})$', val)
        if m_slash:
            m_str, d_str, y_str = m_slash.groups()
            try:
                month = int(m_str)
                day = int(d_str)
                year = int(y_str)
                if len(y_str) == 4 and not (1990 <= year <= 2100):
                    return False
                return 1 <= month <= 12 and 1 <= day <= 31
            except ValueError:
                return False

        # Match YYYY-MM-DD
        m_iso = re.match(r'^([0-9]{4})-([0-9]{1,2})-([0-9]{1,2})$', val)
        if m_iso:
            y_str, m_str, d_str = m_iso.groups()
            try:
                year = int(y_str)
                month = int(m_str)
                day = int(d_str)
                return (1990 <= year <= 2100) and (1 <= month <= 12) and (1 <= day <= 31)
            except ValueError:
                return False

        return False

    @staticmethod
    def _scope_fbo_block_html(block_html: str, icao: str) -> str:
        """
        Tightly bound an FBO HTML block to its own row/container so contacts
        (phone, email, website, radio freq) never bleed across sibling FBOs
        or into trailing page sections/footers.
        """
        if not block_html:
            return ""

        scoped = block_html
        clean_icao = (icao or "").strip().upper()
        if clean_icao:
            icao_alt = clean_icao[1:] if clean_icao.startswith("K") and len(clean_icao) in (4, 5) else clean_icao
            pat_icao = f"(?:{re.escape(clean_icao)}|{re.escape(icao_alt)})"
            anchor_re = re.compile(
                r'<a\s+[^>]*href=["\'](?:https?://[^/"\'>]+)?/airport/' + pat_icao + r'/([A-Za-z0-9_\-]+)["\']',
                re.IGNORECASE,
            )
            first_slug = None
            for m in anchor_re.finditer(scoped):
                slug = m.group(1).lower()
                if slug in NON_FBO_SLUGS:
                    continue
                if first_slug is None:
                    first_slug = slug
                elif slug != first_slug:
                    scoped = scoped[:m.start()]
                    break

        table_depth = 0
        opened_top_tr = False
        for m in re.finditer(r'<(/?)(table|tr)\b[^>]*>', scoped, re.IGNORECASE):
            is_close = bool(m.group(1))
            tag = m.group(2).lower()
            if tag == "table":
                if not is_close:
                    table_depth += 1
                else:
                    if table_depth == 0:
                        return scoped[:m.start()]
                    table_depth -= 1
            elif table_depth == 0:
                if not is_close:
                    if opened_top_tr:
                        return scoped[:m.start()]
                    opened_top_tr = True
                else:
                    return scoped[:m.end()]

        return scoped

    def _parse_single_fbo_block(self, block_html, icao):
        """Parse FBO name, phone, radio freq, notes, and fuel table from an FBO block."""
        scoped_html = self._scope_fbo_block_html(block_html, icao)
        unescaped_html = html.unescape(scoped_html)
        plain_block_text = clean_text(scoped_html)

        # 1. FBO Name
        fbo_name = "Airport Fuel Facility"
        m_name = re.search(r'<a\s+[^>]*href=["\'](?:https?://[^/"\'>]+)?/airport/[^/]+/([A-Za-z0-9_\-]+)["\'][^>]*>([\s\S]*?)</a>', scoped_html, re.IGNORECASE)
        if m_name:
            cand = clean_text(re.sub(r'<[^>]+>', '', m_name.group(2)))
            if not cand:
                m_alt = re.search(r'<img\s+[^>]*\b(?:alt|title)=["\']([^"\']+)["\']', m_name.group(2), re.IGNORECASE)
                if m_alt:
                    cand = clean_text(m_alt.group(1))
            slug = m_name.group(1).lower()
            if cand and slug not in NON_FBO_SLUGS and "more info" not in cand.lower():
                fbo_name = cand
            else:
                sub_anchors = re.findall(r'<a\s+[^>]*href=["\'](?:https?://[^/"\'>]+)?/airport/[^/]+/' + re.escape(m_name.group(1)) + r'["\'][^>]*>([\s\S]*?)</a>', scoped_html, re.IGNORECASE)
                for sa in sub_anchors:
                    t = clean_text(re.sub(r'<[^>]+>', '', sa))
                    if not t:
                        m_sa_alt = re.search(r'<img\s+[^>]*\b(?:alt|title)=["\']([^"\']+)["\']', sa, re.IGNORECASE)
                        if m_sa_alt:
                            t = clean_text(m_sa_alt.group(1))
                    if t and "more info" not in t.lower():
                        fbo_name = t
                        break

        if fbo_name == "Airport Fuel Facility":
            m_header = re.search(r'<h[234][^>]*>([^<]+)</h[234]>', scoped_html, re.IGNORECASE)
            if m_header:
                cand_hdr = clean_text(m_header.group(1))
                if not _is_bogus_fbo_name(cand_hdr):
                    fbo_name = cand_hdr
            if fbo_name == "Airport Fuel Facility":
                m_bold = re.search(r'<b>([^<]+)</b>', scoped_html, re.IGNORECASE)
                if m_bold:
                    cand = clean_text(m_bold.group(1))
                    if len(cand) > 3 and not _is_bogus_fbo_name(cand) and not any(k in cand.lower() for k in ('fuel', 'price', 'phone', 'unicom', 'guaranteed')):
                        fbo_name = cand

        # 2. Phone Number (extracted from visible text within this FBO's own block only)
        phone = "N/A"
        m_phone = re.search(
            r'(?:Phone|Tel|Telephone)?\s*:?\s*(?<!\d)(\(?\d{3}\)?[-.\s]?\d{3}[-.\s]?\d{4})(?!\d)',
            plain_block_text,
            re.IGNORECASE,
        )
        if m_phone:
            phone = m_phone.group(1).strip()

        # 3. Radio / UNICOM / ASRI & optional email/website contacts
        unicom = None
        m_freq = re.search(
            r'(?:UNICOM|Frequency|Freq|ASRI?|ARINC)\s*:?\s*([1-9]\d{2}\.\d{1,3})',
            plain_block_text,
            re.IGNORECASE,
        )
        if m_freq:
            unicom = m_freq.group(1).strip()

        fbo_email = ""
        for m_mailto in re.finditer(r'mailto:([^"\'>\s?]+)', unescaped_html, re.IGNORECASE):
            cand_email = urllib.parse.unquote(m_mailto.group(1)).strip().lower()
            m_addr = re.match(r'^([A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,})$', cand_email)
            if m_addr and not cand_email.endswith("@airnav.com") and not cand_email.endswith(".airnav.com"):
                fbo_email = m_addr.group(1)
                break

        fbo_website = ""
        _skip_hosts = (
            "airnav.com",
            "doubleclick.net",
            "googlesyndication.com",
            "googleadservices.com",
            "googletagmanager.com",
        )
        for m_href in re.finditer(r'href=["\'](https?://[^"\'>\s]+)["\']', unescaped_html, re.IGNORECASE):
            href_val = m_href.group(1).strip()
            host = (urllib.parse.urlsplit(href_val).hostname or "").lower()
            if host and not any(host == sh or host.endswith("." + sh) for sh in _skip_hosts):
                fbo_website = href_val[:255]
                break

        # 4. Notes / Guarantee / Brand / Hours
        notes_parts = []
        fbo_brand = ""
        for brand in ('Titan', 'Phillips 66', 'Shell', 'Avfuel', 'AVFUEL', 'Epic', 'World Fuel Services', 'World Fuel', 'Chevron', 'ExxonMobil'):
            if brand.lower() in scoped_html.lower():
                fbo_brand = brand
                notes_parts.append(brand)
                break

        if '24/7' in scoped_html or '24-hour' in scoped_html or '24 hr' in scoped_html:
            notes_parts.append("24/7 self-serve access")

        if 'guaranteed' in scoped_html.lower():
            m_guar = re.search(r'Guaranteed\s+(?:price\s+)?through\s+([A-Za-z0-9\-\s,]+)', scoped_html, re.IGNORECASE)
            if m_guar:
                notes_parts.append(f"Guaranteed through {clean_text(m_guar.group(1))}")
            else:
                notes_parts.append("Guaranteed Price")

        quote_date = None
        m_quote = re.search(r'(?:Quote|Updated|As of)[:\s]+([0-9]{1,2}-[A-Za-z]{3}(?:-[0-9]{2,4})?|[0-9]{1,2}/[0-9]{1,2}/[0-9]{2,4})', scoped_html, re.IGNORECASE)
        if m_quote and self._is_valid_date_str(m_quote.group(1)):
            quote_date = m_quote.group(1)
            notes_parts.append(f"Quote: {quote_date}")
        else:
            m_date = re.search(r'(?<!through\s)\b([0-9]{1,2}-[A-Za-z]{3}(?:-[0-9]{2,4})?|[0-9]{1,2}/[0-9]{1,2}/[0-9]{2,4})\b', scoped_html, re.IGNORECASE)
            if m_date and self._is_valid_date_str(m_date.group(1)):
                quote_date = m_date.group(1)
                notes_parts.append(f"Quote: {quote_date}")

        if unicom:
            notes_parts.append(f"UNICOM: {unicom}")

        notes = " • ".join(notes_parts) if notes_parts else "Retail FBO Fuel & Line Services"

        # 5. Extract Fuels
        fuels_dict = self._extract_fuels_from_text_or_table(scoped_html)

        return {
            "name": fbo_name,
            "brand": fbo_brand,
            "phone": phone,
            "email": fbo_email,
            "website": fbo_website,
            "unicom_freq": unicom or "",
            "notes": notes,
            "quote_date": quote_date,
            "fuels": fuels_dict
        }

    def _extract_fuels_from_text_or_table(self, html_snippet):
        """Extract fuel dictionary with standardized keys (100LL_SS, 100LL_FS, etc.)."""
        fuels = {}

        # 1. First try structured HTML table parsing
        parser = AirNavHTMLStripper()
        try:
            parser.feed(html_snippet)
        except Exception:
            pass

        for table in parser.tables:
            matrix_parsed = self._parse_matrix_table(table, fuels)
            if not matrix_parsed:
                for row in table:
                    cells = [clean_text("".join(c)) for c in row]
                    if any(cells):
                        self._parse_row_into_fuels(cells, fuels)

        # 2. Text fallback only on stripped plain text and requiring explicit $ + decimal price
        plain_text = clean_text(html_snippet)
        fuel_patterns = [
            r'(?:^|[^\w])(100LL|94UL|UL94|100UL|G100UL|100R|MOGAS|SAF|JET[\s\-]?A)\s*(?:\(([^)]+)\)|([A-Za-z\s]{1,24}))?[:\s]+\$\s*([0-9]+\.[0-9]{1,3})',
            r'\$\s*([0-9]+\.[0-9]{1,3})\s+(?:for\s+)?(100LL|94UL|UL94|100UL|G100UL|100R|MOGAS|SAF|JET[\s\-]?A)\s*(?:\(([^)]+)\)|([A-Za-z\s]{1,24}))?'
        ]

        for pat in fuel_patterns:
            for m in re.finditer(pat, plain_text, re.IGNORECASE):
                groups = m.groups()
                if '(100LL' in pat:
                    raw_type, s1, s2, raw_price = groups[0], groups[1], groups[2], groups[3]
                    raw_svc = s1 or s2 or ""
                else:
                    raw_price, raw_type, s1, s2 = groups[0], groups[1], groups[2], groups[3]
                    raw_svc = s1 or s2 or ""

                f_type = normalize_fuel_type(raw_type)
                price_val = parse_price_val(raw_price)
                if f_type and price_val:
                    svc = normalize_service_type(raw_svc, default="Self-Serve" if f_type != "Jet-A" else "Full-Serve")
                    self._add_fuel_entry(fuels, f_type, svc, price_val)

        return fuels

    def _parse_matrix_table(self, table, fuels_dict):
        """
        Parses AirNav matrix fuel tables where columns represent fuel grades
        and rows represent service types (FS, SS) with prices, or vice-versa.
        Maintains strict 1-to-1 column alignment across all empty and populated cells.
        """
        if not table or len(table) < 2:
            return False

        # Pattern A: Columns are fuel grades, rows are service types (Full-Serve, Self-Serve)
        header_row_idx = -1
        fuel_cols = {}

        for r_idx, row in enumerate(table):
            cells_text = [clean_text("".join(c)) for c in row]
            row_str = " ".join(cells_text).lower()
            if any(k in row_str for k in ('100ll', '94ul', 'ul94', '100ul', 'g100ul', '100r', 'mogas', 'jet', 'saf')):
                header_row_idx = r_idx
                current_fuel = None
                for c_idx, cell in enumerate(row):
                    c_text = clean_text("".join(cell))
                    f_type = normalize_fuel_type(c_text)
                    if f_type:
                        current_fuel = f_type
                        fuel_cols[c_idx] = f_type
                    elif current_fuel and not c_text:
                        fuel_cols[c_idx] = current_fuel
                    else:
                        current_fuel = None
                if fuel_cols:
                    break

        if header_row_idx != -1 and fuel_cols:
            found_any = False
            for row in table[header_row_idx + 1:]:
                cells_text = [clean_text("".join(c)) for c in row]
                if not any(cells_text):
                    continue

                # Determine service type for this row
                service_type = None
                first_cell = cells_text[0].lower() if cells_text else ""
                if any(k in first_cell for k in ('fs', 'full', 'line', 'truck', 'assisted')):
                    service_type = "Full-Serve"
                elif any(k in first_cell for k in ('ss', 'self', 'island', 'card', '24/7', 'kiosk')):
                    service_type = "Self-Serve"

                if not service_type:
                    # Check non-fuel cells in this row for service type indicator
                    for c_idx, c_text in enumerate(cells_text):
                        if c_idx not in fuel_cols:
                            c_low = c_text.lower()
                            if any(k in c_low for k in ('fs', 'full', 'line', 'truck', 'assisted')):
                                service_type = "Full-Serve"
                                break
                            elif any(k in c_low for k in ('ss', 'self', 'island', 'card', '24/7', 'kiosk')):
                                service_type = "Self-Serve"
                                break

                if not service_type:
                    continue

                for c_idx, f_type in fuel_cols.items():
                    if c_idx < len(row):
                        cell_text = clean_text("".join(row[c_idx]))
                        if not cell_text or any(dash in cell_text for dash in ('---', '--', 'n/a', 'none')):
                            continue
                        p_val = parse_price_val(cell_text)
                        if p_val is not None:
                            self._add_fuel_entry(fuels_dict, f_type, service_type, p_val)
                            found_any = True

            if found_any:
                return True

        # Pattern B: Columns are service types (Self-Serve, Full-Serve), rows are fuel grades (94UL, Jet A, etc.)
        svc_header_row_idx = -1
        svc_cols = {}

        for r_idx, row in enumerate(table):
            cells_text = [clean_text("".join(c)) for c in row]
            row_str = " ".join(cells_text).lower()
            if any(k in row_str for k in ('self', 'full', 'ss', 'fs')):
                for c_idx, cell in enumerate(row):
                    c_text = clean_text("".join(cell))
                    c_low = c_text.lower()
                    if any(k in c_low for k in ('fs', 'full', 'line', 'truck')):
                        svc_cols[c_idx] = "Full-Serve"
                    elif any(k in c_low for k in ('ss', 'self', 'island', 'card')):
                        svc_cols[c_idx] = "Self-Serve"
                if svc_cols:
                    svc_header_row_idx = r_idx
                    break

        if svc_header_row_idx != -1 and svc_cols:
            found_any = False
            for row in table[svc_header_row_idx + 1:]:
                cells_text = [clean_text("".join(c)) for c in row]
                if not any(cells_text):
                    continue

                # Find fuel type in this row
                f_type = None
                for c_idx, c_text in enumerate(cells_text):
                    if c_idx not in svc_cols:
                        cand = normalize_fuel_type(c_text)
                        if cand:
                            f_type = cand
                            break

                if not f_type:
                    continue

                for c_idx, svc in svc_cols.items():
                    if c_idx < len(row):
                        cell_text = clean_text("".join(row[c_idx]))
                        if not cell_text or any(dash in cell_text for dash in ('---', '--', 'n/a', 'none')):
                            continue
                        p_val = parse_price_val(cell_text)
                        if p_val is not None:
                            self._add_fuel_entry(fuels_dict, f_type, svc, p_val)
                            found_any = True

            if found_any:
                return True

        return False

    def _parse_row_into_fuels(self, cells, fuels_dict):
        """Analyze a list of table cells in a row to detect fuel type, price, and service."""
        row_text = " ".join(cells).lower()
        if not any(k in row_text for k in ('100ll', '94ul', 'ul94', '100ul', 'g100ul', '100r', 'mogas', 'saf', 'jet a', 'jet-a', 'jeta', 'turbine', 'avgas')):
            return

        # Check if individual cells contain distinct fuel types + prices
        distinct_fuels_found = False
        for cell in cells:
            cand_type = normalize_fuel_type(cell)
            cand_price = parse_price_val(cell)
            if cand_type and cand_price:
                svc = normalize_service_type(cell, default="Full-Serve" if cand_type in ("Jet-A", "SAF") else "Self-Serve")
                self._add_fuel_entry(fuels_dict, cand_type, svc, cand_price)
                distinct_fuels_found = True

        if distinct_fuels_found:
            return

        # Find the single fuel type in this row
        f_type = None
        f_idx = -1
        for idx, cell in enumerate(cells):
            cand = normalize_fuel_type(cell)
            if cand:
                f_type = cand
                f_idx = idx
                break

        if not f_type:
            return

        # Check if explicit service indicators exist in any cell
        service_type = None
        for cell in cells:
            if any(k in cell.lower() for k in ('self', 'ss', 'island', 'full', 'fs', 'truck')):
                service_type = normalize_service_type(cell)
                break

        sub_cells = cells[f_idx + 1:] if f_idx >= 0 else cells

        # If explicit service was given in the row (e.g. [100LL, $6.15, Self Service] or [100LL (Full Service), $6.85])
        if service_type:
            price_vals = [parse_price_val(c) for c in sub_cells if parse_price_val(c) is not None]
            if price_vals:
                self._add_fuel_entry(fuels_dict, f_type, service_type, price_vals[0])
            return

        # If no explicit service was specified, check positional columns (e.g. [Fuel, SS Price, FS Price])
        if len(sub_cells) == 2:
            p_ss = parse_price_val(sub_cells[0])
            p_fs = parse_price_val(sub_cells[1])
            if p_ss is not None or p_fs is not None:
                if p_ss is not None:
                    self._add_fuel_entry(fuels_dict, f_type, "Self-Serve", p_ss)
                if p_fs is not None:
                    self._add_fuel_entry(fuels_dict, f_type, "Full-Serve", p_fs)
                return

        price_vals = [parse_price_val(c) for c in sub_cells if parse_price_val(c) is not None]
        if price_vals:
            if len(price_vals) >= 2:
                self._add_fuel_entry(fuels_dict, f_type, "Self-Serve", price_vals[0])
                self._add_fuel_entry(fuels_dict, f_type, "Full-Serve", price_vals[1])
            else:
                default_svc = "Full-Serve" if f_type in ("Jet-A", "SAF") else "Self-Serve"
                self._add_fuel_entry(fuels_dict, f_type, default_svc, price_vals[0])

    def _add_fuel_entry(self, fuels_dict, f_type, service, price):
        """Generate canonical key and label for fuels dictionary."""
        svc_code = "SS" if service == "Self-Serve" else "FS"

        if f_type == "100LL":
            key = f"100LL_{svc_code}"
            label = f"100LL Avgas ({service})"
        elif f_type == "94UL":
            key = f"94UL_{svc_code}"
            label = f"94UL Unleaded ({service})"
        elif f_type == "100UL":
            key = f"100UL_{svc_code}"
            label = f"100UL Unleaded ({service})"
        elif f_type == "100R":
            key = f"100R_{svc_code}"
            label = f"100R Swift Fuel ({service})"
        elif f_type == "Mogas":
            key = f"MOGAS_{svc_code}"
            label = f"Mogas (Ethanol-Free {service})"
        elif f_type == "SAF":
            key = "SAF"
            label = f"SAF Sustainable Aviation Fuel ({service})"
        elif f_type == "Jet-A":
            key = "JET_A"
            label = f"Jet-A Turbine Fuel ({service})"
        else:
            key = f"{f_type}_{svc_code}"
            label = f"{f_type} ({service})"

        if key in fuels_dict:
            if price < fuels_dict[key]["price"]:
                fuels_dict[key]["price"] = price
        else:
            fuels_dict[key] = {
                "price": price,
                "type": f_type,
                "service": service,
                "label": label
            }

    def _scan_fuel_tables_fallback(self, html_str):
        """Fallback scanner when no standard FBO block headers were matched."""
        fuels = self._extract_fuels_from_text_or_table(html_str)
        if fuels:
            fbo = {
                "name": "Airport Fuel Island",
                "phone": "N/A",
                "notes": "Public Retail Fuel Feed",
                "fuels": fuels
            }
            return fuels, fbo
        return {}, None

    def _build_negative_record(self, icao):
        clean_icao = icao.strip().upper()
        clean_faa = clean_icao[1:] if (clean_icao.startswith("K") and len(clean_icao) == 4 and not clean_icao[1:].isdigit()) else clean_icao
        return {
            "icao": clean_icao,
            "faa": clean_faa,
            "fbos": [],
            "best_price": None,
            "primary_fuel": "None",
            "fuels_available": [],
            "no_fuel_reported": True,
            "last_updated": time.strftime("%Y-%m-%d"),
            "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "source": "Live Fuel Feed",
        }

    def get_airport_fuel(self, icao, force_refresh=False):
        """
        Fetch real-time fuel data for an airport ICAO.
        Uses cache unless expired or force_refresh is True, with singleflight coalescing.
        """
        clean_icao = icao.strip().upper()
        if not force_refresh:
            cached = self.get_from_cache(clean_icao, allow_expired=False)
            if cached:
                self.guard.record_cache_hit()
                cached["from_cache"] = True
                return cached

        with self.guard.singleflight(f"airport:{clean_icao}") as (is_leader, waited):
            if waited:
                waited_entry = self.get_cache_entry(clean_icao)
                if waited_entry and (
                    (not force_refresh and not waited_entry["is_expired"])
                    or (force_refresh and waited_entry["age_seconds"] < 30.0)
                ):
                    self.guard.record_cache_hit()
                    cached = waited_entry["data"]
                    cached["from_cache"] = True
                    return cached

            try:
                html_content = self.fetch_airport_html(clean_icao)
                parsed = self.parse_airport_fuel(html_content, icao=clean_icao)
                if parsed:
                    parsed["from_cache"] = False
                    if not parsed.get("fbos") and parsed.get("best_price") is None:
                        parsed["no_fuel_reported"] = True
                        self.save_to_cache(clean_icao, parsed, negative=True)
                    else:
                        parsed["no_fuel_reported"] = False
                        self.save_to_cache(clean_icao, parsed, negative=False)
                    return parsed
            except urllib.error.HTTPError as http_err:
                if http_err.code == 404:
                    neg_record = self._build_negative_record(clean_icao)
                    neg_record["from_cache"] = False
                    self.save_to_cache(clean_icao, neg_record, negative=True)
                    return neg_record
                cached_stale = self.get_from_cache(clean_icao, allow_expired=True)
                if cached_stale:
                    self.guard.record_stale_fallback()
                    cached_stale["from_cache"] = True
                    cached_stale["_stale_fallback"] = True
                    cached_stale["stale_reason"] = str(http_err)
                    return cached_stale
                raise
            except Exception as e:
                cached_stale = self.get_from_cache(clean_icao, allow_expired=True)
                if cached_stale:
                    self.guard.record_stale_fallback()
                    cached_stale["from_cache"] = True
                    cached_stale["_stale_fallback"] = True
                    cached_stale["stale_reason"] = str(e)
                    return cached_stale
                raise

        return None

    # Alias fetch_airport_fuel to get_airport_fuel for consistent API parity
    def fetch_airport_fuel(self, icao, force_refresh=False):
        """Alias for get_airport_fuel to query single-airport fuel prices directly."""
        return self.get_airport_fuel(icao, force_refresh=force_refresh)

    def fetch_local_fuel_html(self, airport_code):
        """
        Fetch raw HTML from AirNav local fuel page for the given airport code.
        Submits an HTTP POST to https://www.airnav.com/fuel/local.html with form-urlencoded body
        (s={airport_code}&maxage=0&submit=), falling back to GET only on raw form or 405,
        and never cascading retries on 429/403/5xx or guard blocks.
        """
        clean_ident = airport_code.strip().upper()
        post_url = f"{self.base_url}/fuel/local.html"

        post_data = urllib.parse.urlencode({
            's': clean_ident,
            'maxage': '0',
            'submit': ''
        }).encode('utf-8')

        headers = self._build_request_headers({
            "Content-Type": "application/x-www-form-urlencoded",
            "Origin": self.base_url,
            "Referer": f"{self.base_url}/fuel/local.html",
        })

        def _is_results_html(html_text):
            if not html_text:
                return False
            lower_text = html_text.lower()
            has_form = bool(re.search(r'<form\b[^>]*action=["\']?(?:/fuel/)?local\.html["\']?', lower_text))
            has_results = bool(
                'fuel prices within' in lower_text or
                re.search(r'within\s+[0-9]+(?:\.[0-9]+)?\s*miles', lower_text) or
                re.search(r'/airport/[a-z0-9]{3,5}', lower_text)
            )
            if has_form and not has_results:
                return False
            return True

        # 1. Primary Method: HTTP POST
        html_resp = None
        should_try_get = False
        self.guard.acquire_upstream_slot("local_fuel", clean_ident, min_delay=self.request_delay)
        try:
            req = urllib.request.Request(post_url, data=post_data, headers=headers, method="POST")
            with _urlopen_with_ssl_fallback(req, timeout=15, allowed_hosts=("www.airnav.com",)) as response:
                html_resp = _read_http_text(response)
                self.guard.record_upstream_result("local_fuel", clean_ident, 200, True)
                if _is_results_html(html_resp):
                    return html_resp
                should_try_get = True
        except urllib.error.HTTPError as e:
            retry_after = parse_retry_after(e.headers.get("Retry-After") if getattr(e, "headers", None) else None)
            self.guard.record_upstream_result("local_fuel", clean_ident, e.code, False, retry_after=retry_after, error_msg=str(e))
            if e.code in (429, 403) or e.code >= 500:
                raise AirNavUpstreamStatusError(
                    f"AirNav returned HTTP {e.code} for local fuel query {clean_ident}",
                    status_code=e.code,
                    retry_after=retry_after,
                ) from e
            if e.code == 404 and clean_ident.startswith('K') and len(clean_ident) in (4, 5):
                alt_ident = clean_ident[1:]
                alt_post_data = urllib.parse.urlencode({'s': alt_ident, 'maxage': '0', 'submit': ''}).encode('utf-8')
                self.guard.acquire_upstream_slot("local_fuel", alt_ident, min_delay=self.request_delay)
                try:
                    req_alt = urllib.request.Request(post_url, data=alt_post_data, headers=headers, method="POST")
                    with _urlopen_with_ssl_fallback(req_alt, timeout=15, allowed_hosts=("www.airnav.com",)) as resp_alt:
                        html_resp = _read_http_text(resp_alt)
                        self.guard.record_upstream_result("local_fuel", alt_ident, 200, True)
                        if _is_results_html(html_resp):
                            return html_resp
                except urllib.error.HTTPError as e_alt:
                    ra_alt = parse_retry_after(e_alt.headers.get("Retry-After") if getattr(e_alt, "headers", None) else None)
                    self.guard.record_upstream_result("local_fuel", alt_ident, e_alt.code, False, retry_after=ra_alt, error_msg=str(e_alt))
                    if e_alt.code in (429, 403) or e_alt.code >= 500:
                        raise AirNavUpstreamStatusError(
                            f"AirNav returned HTTP {e_alt.code} for local fuel query {alt_ident}",
                            status_code=e_alt.code,
                            retry_after=ra_alt,
                        ) from e_alt
                except AirNavGuardBlocked:
                    raise
                except Exception as e_alt:
                    self.guard.record_upstream_result("local_fuel", alt_ident, None, False, error_msg=str(e_alt))
                    raise RuntimeError(f"Failed to fetch AirNav local fuel page for {airport_code}: {e_alt}") from e_alt
            elif e.code == 405:
                should_try_get = True
            else:
                raise RuntimeError(f"Failed to fetch AirNav local fuel page for {airport_code}: {e}") from e
        except (AirNavGuardBlocked, AirNavUpstreamStatusError):
            raise
        except Exception as e:
            self.guard.record_upstream_result("local_fuel", clean_ident, None, False, error_msg=str(e))
            raise RuntimeError(f"Failed to fetch AirNav local fuel page for {airport_code}: {e}") from e

        if not should_try_get:
            if html_resp:
                return html_resp
            raise RuntimeError(f"No results found on AirNav local fuel page for {airport_code}")

        # 2. Fallback Method: HTTP GET only when POST returned raw search form or 405
        get_url = f"{self.base_url}/fuel/local.html?s={urllib.parse.quote(clean_ident)}&maxage=0&submit=true"
        get_headers = self._build_request_headers({"Referer": f"{self.base_url}/fuel/local.html"})
        self.guard.acquire_upstream_slot("local_fuel_get", clean_ident, min_delay=self.request_delay)

        try:
            req_get = urllib.request.Request(get_url, headers=get_headers)
            with _urlopen_with_ssl_fallback(req_get, timeout=15, allowed_hosts=("www.airnav.com",)) as response:
                html_resp = _read_http_text(response)
                self.guard.record_upstream_result("local_fuel_get", clean_ident, 200, True)
                if _is_results_html(html_resp):
                    return html_resp
        except urllib.error.HTTPError as e:
            retry_after = parse_retry_after(e.headers.get("Retry-After") if getattr(e, "headers", None) else None)
            self.guard.record_upstream_result("local_fuel_get", clean_ident, e.code, False, retry_after=retry_after, error_msg=str(e))
            if e.code in (429, 403) or e.code >= 500:
                raise AirNavUpstreamStatusError(
                    f"AirNav returned HTTP {e.code} for local fuel query {clean_ident}",
                    status_code=e.code,
                    retry_after=retry_after,
                ) from e
            if e.code == 404 and clean_ident.startswith('K') and len(clean_ident) in (4, 5):
                alt_ident = clean_ident[1:]
                alt_get_url = f"{self.base_url}/fuel/local.html?s={urllib.parse.quote(alt_ident)}&maxage=0&submit=true"
                self.guard.acquire_upstream_slot("local_fuel_get", alt_ident, min_delay=self.request_delay)
                try:
                    req_alt_get = urllib.request.Request(alt_get_url, headers=get_headers)
                    with _urlopen_with_ssl_fallback(req_alt_get, timeout=15, allowed_hosts=("www.airnav.com",)) as resp_alt_get:
                        html_resp = _read_http_text(resp_alt_get)
                        self.guard.record_upstream_result("local_fuel_get", alt_ident, 200, True)
                        if _is_results_html(html_resp):
                            return html_resp
                except urllib.error.HTTPError as e2:
                    ra2 = parse_retry_after(e2.headers.get("Retry-After") if getattr(e2, "headers", None) else None)
                    self.guard.record_upstream_result("local_fuel_get", alt_ident, e2.code, False, retry_after=ra2, error_msg=str(e2))
                    if e2.code in (429, 403) or e2.code >= 500:
                        raise AirNavUpstreamStatusError(
                            f"AirNav returned HTTP {e2.code} for local fuel query {alt_ident}",
                            status_code=e2.code,
                            retry_after=ra2,
                        ) from e2
                except AirNavGuardBlocked:
                    raise
                except Exception as e2:
                    self.guard.record_upstream_result("local_fuel_get", alt_ident, None, False, error_msg=str(e2))
            raise
        except (AirNavGuardBlocked, AirNavUpstreamStatusError):
            raise
        except Exception as e:
            self.guard.record_upstream_result("local_fuel_get", clean_ident, None, False, error_msg=str(e))
            raise RuntimeError(f"Failed to fetch AirNav local fuel page for {airport_code}: {e}") from e

        if html_resp:
            return html_resp

        raise RuntimeError(f"No results found on AirNav local fuel page for {airport_code}")

    def parse_local_fuel_html(self, html_content, source_airport=None):
        """
        Parse AirNav local fuel page (https://www.airnav.com/fuel/local.html)
        and extract all airport listings within the radius, their FBOs, brand networks,
        quote update dates, and fuel rates.
        Returns a standardized dictionary ready for AvGas Map.
        """
        if not html_content:
            return None

        # 1. Extract radius and source airport from title/headers
        radius_miles = None
        extracted_source = None

        # Clean header text snippet to avoid issues with tags, entities (&nbsp;), or linebreaks
        header_sample = html_content[:15000] if html_content else ""
        clean_header = html.unescape(header_sample)
        clean_header = clean_header.replace('\xa0', ' ')
        clean_header = re.sub(r'<[^>]+>', ' ', clean_header)
        clean_header = re.sub(r'\s+', ' ', clean_header)

        # Regex on cleaned text: "Fuel prices within 30 miles of KSQL" / "within 45 NM of KSQL" / "within 30.5 miles of KSQL"
        m_title = re.search(
            r'(?:Fuel\s+prices\s+within|prices\s+within|within)\s+([0-9]+(?:\.[0-9]+)?)\s*(?:miles?|nautical\s+miles?|nm|mi)\s+(?:of|from)\s+([A-Za-z0-9]{3,5})\b',
            clean_header,
            re.IGNORECASE
        )
        if m_title:
            try:
                r_val = float(m_title.group(1))
                radius_miles = int(r_val) if r_val.is_integer() else round(r_val, 1)
            except Exception:
                radius_miles = None
            extracted_source = m_title.group(2).upper().strip()
        else:
            # Try raw HTML pattern matching in case tags weren't fully cleaned
            m_raw = re.search(
                r'(?:Fuel\s+prices\s+within|prices\s+within|within)\s+([0-9]+(?:\.[0-9]+)?)\s*(?:miles?|nautical\s+miles?|nm|mi)\s+(?:of|from)\s+(?:<[^>]+>)*([A-Za-z0-9]{3,5})\b',
                html_content,
                re.IGNORECASE
            )
            if m_raw:
                try:
                    r_val = float(m_raw.group(1))
                    radius_miles = int(r_val) if r_val.is_integer() else round(r_val, 1)
                except Exception:
                    radius_miles = None
                extracted_source = m_raw.group(2).upper().strip()
            else:
                m_rad_only = re.search(
                    r'(?:Fuel\s+prices\s+within|prices\s+within|within)\s+([0-9]+(?:\.[0-9]+)?)\s*(?:miles?|nautical\s+miles?|nm|mi)\b',
                    clean_header,
                    re.IGNORECASE
                )
                if m_rad_only:
                    try:
                        r_val = float(m_rad_only.group(1))
                        radius_miles = int(r_val) if r_val.is_integer() else round(r_val, 1)
                    except Exception:
                        radius_miles = None
                else:
                    m_rad_raw = re.search(
                        r'(?:Fuel\s+prices\s+within|prices\s+within|within)\s+([0-9]+(?:\.[0-9]+)?)\s*(?:miles?|nautical\s+miles?|nm|mi)\b',
                        html_content,
                        re.IGNORECASE
                    )
                    if m_rad_raw:
                        try:
                            r_val = float(m_rad_raw.group(1))
                            radius_miles = int(r_val) if r_val.is_integer() else round(r_val, 1)
                        except Exception:
                            radius_miles = None

        source_ident = (source_airport or extracted_source or "UNKNOWN").upper().strip()
        now_date = time.strftime("%Y-%m-%d")
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

        # Check if html_content is just the search form without results
        lower_content = html_content.lower()
        has_form = bool(re.search(r'<form\b[^>]*action=["\']?(?:/fuel/)?local\.html["\']?', lower_content))
        has_results = bool(
            'fuel prices within' in lower_content or
            re.search(r'within\s+[0-9]+(?:\.[0-9]+)?\s*(?:miles?|nm|mi)', lower_content) or
            re.search(r'/airport/[a-z0-9]{3,5}', lower_content)
        )
        if has_form and not has_results:
            return {
                "success": False,
                "source_airport": source_ident,
                "radius_miles": radius_miles if radius_miles is not None else 45,
                "count": 0,
                "fetched_at": now_iso,
                "airports": [],
                "target": None
            }

        # 2. Table parsing using AirNavHTMLStripper
        parser = AirNavHTMLStripper()
        try:
            parser.feed(html_content)
        except Exception:
            pass

        airports_dict = {}  # icao -> apt dict
        current_apt = None

        for table in parser.tables:
            if not table or len(table) < 2:
                continue

            # 1. Ensure appropriate column headers on row 1 of the table to determine fuel types before assigning indices
            header_fuel_cols = []  # list of (col_idx, f_type) from row 1
            header_cells_cleaned = []
            header_row_idx = -1

            for r_idx, row in enumerate(table):
                cells_text = [clean_text("".join(c)) for c in row]
                row_str = " ".join(cells_text).lower()
                if any(k in row_str for k in ('100ll', 'g100ul', '100ul', 'ul94', '94ul', 'jet a', 'jet-a', 'saf', '100r', 'mogas', 'avgas')):
                    header_row_idx = r_idx
                    header_cells_cleaned = cells_text
                    for c_idx, cell in enumerate(row):
                        c_text = clean_text("".join(cell))
                        f_type = normalize_fuel_type(c_text)
                        if f_type:
                            header_fuel_cols.append((c_idx, f_type))
                    if header_fuel_cols:
                        break

            if not header_fuel_cols or header_row_idx == -1:
                continue

            def _build_row_fuel_map(data_row_cells):
                """
                Determine column index to fuel type mapping for a data row based on row 1 headers.
                Computes column offsets relative to the first header fuel column based on leading
                columns (ICAO, FBO name, Brand) to prevent column drift and misalignments.
                """
                if not header_fuel_cols or not data_row_cells:
                    return {}

                fuel_headers = [f_type for _, f_type in header_fuel_cols]
                num_data = len(data_row_cells)

                # Determine where the fuel data columns begin in the data row:
                if re.search(r'\$[0-9]+(?:\.[0-9]+)?|\bSS\b|\bFS\b', data_row_cells[0], re.IGNORECASE):
                    data_fuel_start = 0
                elif len(data_row_cells) >= 2 and re.search(r'\$[0-9]+(?:\.[0-9]+)?|\bSS\b|\bFS\b', data_row_cells[1], re.IGNORECASE):
                    data_fuel_start = 1
                elif len(data_row_cells) >= 4 and data_row_cells[2].strip() and not re.search(r'\$[0-9]+(?:\.[0-9]+)?|\bSS\b|\bFS\b', data_row_cells[2], re.IGNORECASE) and re.search(r'\$[0-9]+(?:\.[0-9]+)?|\bSS\b|\bFS\b', data_row_cells[3], re.IGNORECASE):
                    data_fuel_start = 3
                else:
                    data_fuel_start = 2

                mapping = {}
                for k, f_type in enumerate(fuel_headers):
                    target_col = data_fuel_start + k
                    if target_col < num_data:
                        mapping[target_col] = f_type
                return mapping

            # Process data rows after header
            for row in table[header_row_idx + 1:]:
                cells_text = [clean_text("".join(c)) for c in row]
                if not cells_text or not any(cells_text):
                    continue

                full_row_str = " ".join(cells_text)
                if not full_row_str.strip() or full_row_str.strip() == '---':
                    continue

                # Skip header/summary/average rows that show regional price averages or ranges (e.g. "$6.23—$13.75 average $7.81")
                if 'average' in full_row_str.lower() or 'avg' in full_row_str.lower() or re.search(r'\$?[0-9]+\.[0-9]{2}\s*[\-—–]\s*\$?[0-9]+\.[0-9]{2}', full_row_str):
                    continue

                # 1. First, check if this row contains fuel rates in the fuel columns
                row_fuel_map = _build_row_fuel_map(cells_text)
                row_fuels = {}
                for data_col, f_type in row_fuel_map.items():
                    if data_col < len(row):
                        cell_raw = "".join(row[data_col])
                        cell_text = clean_text(cell_raw)
                        if not cell_text or any(dash in cell_text.lower() for dash in ('---', '--', 'n/a', 'none')):
                            continue

                        # SS prices
                        m_ss = re.findall(r'\bSS\b[^\$0-9]*\$?\s*([0-9]+(?:\.[0-9]{1,3})?)', cell_text, re.IGNORECASE)
                        if not m_ss:
                            m_ss = re.findall(r'\$?\s*([0-9]+(?:\.[0-9]{1,3})?)[^\$0-9]*\bSS\b', cell_text, re.IGNORECASE)

                        # FS prices
                        m_fs = re.findall(r'\bFS\b[^\$0-9]*\$?\s*([0-9]+(?:\.[0-9]{1,3})?)', cell_text, re.IGNORECASE)
                        if not m_fs:
                            m_fs = re.findall(r'\$?\s*([0-9]+(?:\.[0-9]{1,3})?)[^\$0-9]*\bFS\b', cell_text, re.IGNORECASE)

                        all_prices = re.findall(r'\$?\s*([0-9]+\.[0-9]{2})', cell_text)

                        if m_ss or m_fs:
                            for p_str in m_ss:
                                p_val = parse_price_val(p_str)
                                if p_val:
                                    self._add_fuel_entry(row_fuels, f_type, "Self-Serve", p_val)

                            for p_str in m_fs:
                                p_val = parse_price_val(p_str)
                                if p_val:
                                    self._add_fuel_entry(row_fuels, f_type, "Full-Serve", p_val)

                            # Handle extra/discount prices in cell (e.g. nested discount boxes like $7.42 at KCVH)
                            matched_strs = set(m_ss + m_fs)
                            extra_prices = [p for p in all_prices if p not in matched_strs]
                            for p_str in extra_prices:
                                p_val = parse_price_val(p_str)
                                if p_val:
                                    if m_fs and not m_ss:
                                        self._add_fuel_entry(row_fuels, f_type, "Full-Serve", p_val)
                                    elif m_ss and not m_fs:
                                        self._add_fuel_entry(row_fuels, f_type, "Self-Serve", p_val)
                                    else:
                                        svc = "Full-Serve" if ("fs" in cell_text.lower() or "full" in cell_text.lower() or f_type in ("Jet-A", "SAF")) else "Self-Serve"
                                        self._add_fuel_entry(row_fuels, f_type, svc, p_val)
                        else:
                            # Neither m_ss nor m_fs explicitly matched in cell text
                            if len(all_prices) >= 2:
                                p_ss = parse_price_val(all_prices[0])
                                p_fs = parse_price_val(all_prices[1])
                                if p_ss:
                                    self._add_fuel_entry(row_fuels, f_type, "Self-Serve", p_ss)
                                if p_fs:
                                    self._add_fuel_entry(row_fuels, f_type, "Full-Serve", p_fs)
                            elif len(all_prices) == 1:
                                p_val = parse_price_val(all_prices[0])
                                if p_val:
                                    svc = "Full-Serve" if ("fs" in cell_text.lower() or "full" in cell_text.lower() or f_type in ("Jet-A", "SAF")) else "Self-Serve"
                                    self._add_fuel_entry(row_fuels, f_type, svc, p_val)

                # 2. If row has NO fuel rates, check if it's an airport header row
                if not row_fuels:
                    first_cell = cells_text[0] if cells_text else ""
                    raw_row_joined = "".join("".join(c) for c in row)
                    m_link = re.search(r'href=["\']?(?:https?://[^/"\'>]+)?/airport/([A-Za-z0-9]{3,5})(?:/|["\'\s>])', raw_row_joined)
                    cand_icao = None
                    dist_val = None
                    bearing_val = None

                    if m_link and m_link.group(1).upper() not in ('FUEL', 'PRICE', 'LOCAL', 'STATE', 'AIRNAV', 'UPDATE') and m_link.group(1).lower() not in NON_FBO_SLUGS:
                        cand_icao = m_link.group(1).upper()
                    else:
                        m_apt = re.search(r'\b([A-Z0-9]{3,5})\b(?:\s+([0-9]+(?:\.[0-9]+)?)\s*(N|NNE|NE|ENE|E|ESE|SE|SSE|S|SSW|SW|WSW|W|WNW|NW|NNW))?', first_cell)
                        if not m_apt or m_apt.group(1).lower() in NON_FBO_SLUGS or m_apt.group(1).upper() in ('FUEL', 'PRICE', 'LOCAL', 'STATE', 'AIRNAV', 'UPDATE', 'TABLE', 'GUARANTEED', 'AIRBOSS'):
                            m_apt = re.search(r'\b([A-Z0-9]{3,5})\b(?:\s+([0-9]+(?:\.[0-9]+)?)\s*(N|NNE|NE|ENE|E|ESE|SE|SSE|S|SSW|SW|WSW|W|WNW|NW|NNW))?', full_row_str)

                        if m_apt and m_apt.group(1).lower() not in NON_FBO_SLUGS and m_apt.group(1).upper() not in ('FUEL', 'PRICE', 'LOCAL', 'STATE', 'AIRNAV', 'UPDATE', 'TABLE', 'GUARANTEED', 'AIRBOSS'):
                            test_code = m_apt.group(1).upper()
                            if re.search(r',\s*[A-Z]{2}\b', full_row_str) or 'airport' in full_row_str.lower() or m_apt.group(2) or test_code == source_ident or (source_ident and test_code in (source_ident, source_ident[1:] if source_ident.startswith('K') else 'K' + source_ident)):
                                cand_icao = test_code

                    if cand_icao:
                        m_dist = re.search(r'([0-9]+(?:\.[0-9]+)?)\s*(N|NNE|NE|ENE|E|ESE|SE|SSE|S|SSW|SW|WSW|W|WNW|NW|NNW)\b', full_row_str)
                        if m_dist:
                            try:
                                dist_val = float(m_dist.group(1))
                            except Exception:
                                dist_val = None
                            bearing_val = m_dist.group(2)

                        m_loc = re.search(r'([A-Za-z0-9\s.,\'()/-]+(?:Airport|Airfield|Field|Heliport|Seaplane|Municipal|Intl|International|Regional|County|Center|Exec|Executive)[A-Za-z0-9\s.,\'()/-]*?)\s+([A-Za-z\s.]+),\s*([A-Z]{2})\b', full_row_str, re.IGNORECASE)
                        if m_loc:
                            apt_name = clean_text(m_loc.group(1))
                            apt_city = clean_text(m_loc.group(2))
                            apt_state = m_loc.group(3).upper()
                        else:
                            m_city_st = re.search(r'([A-Za-z\s.]+),\s*([A-Z]{2})\b', full_row_str)
                            if m_city_st:
                                apt_city = clean_text(m_city_st.group(1))
                                apt_state = m_city_st.group(2).upper()
                                name_part = full_row_str[:m_city_st.start()]
                                apt_name = clean_text(name_part)
                            else:
                                apt_name = f"{cand_icao} Airport"
                                apt_city = ""
                                apt_state = ""

                        # Strip leading ICAO code and distance/bearing from airport name
                        if apt_name:
                            apt_name = re.sub(r'^\s*' + re.escape(cand_icao) + r'\b', '', apt_name, flags=re.IGNORECASE).strip()
                            if dist_val is not None and bearing_val:
                                dist_int = int(dist_val) if dist_val.is_integer() else dist_val
                                apt_name = re.sub(r'^\s*' + re.escape(str(dist_int)) + r'\s+' + re.escape(bearing_val) + r'\b', '', apt_name, flags=re.IGNORECASE).strip()
                                apt_name = re.sub(r'^\s*' + re.escape(str(dist_val)) + r'\s+' + re.escape(bearing_val) + r'\b', '', apt_name, flags=re.IGNORECASE).strip()
                            apt_name = clean_text(apt_name)

                        clean_faa = cand_icao[1:] if (cand_icao.startswith("K") and len(cand_icao) == 4 and not cand_icao[1:].isdigit()) else cand_icao

                        if cand_icao not in airports_dict:
                            current_apt = {
                                "icao": cand_icao,
                                "faa": clean_faa,
                                "name": apt_name or f"{cand_icao} Airport",
                                "city": apt_city,
                                "state": apt_state,
                                "distance_nm": dist_val,
                                "bearing": bearing_val,
                                "fbos": [],
                                "best_price": None,
                                "primary_fuel": "None",
                                "fuels_available": [],
                                "last_updated": now_date,
                                "fetched_at": now_iso,
                                "source": "Regional Fuel Feed"
                            }
                            airports_dict[cand_icao] = current_apt
                        else:
                            current_apt = airports_dict[cand_icao]
                            if apt_name and (not current_apt.get("name") or current_apt["name"].endswith("Airport")):
                                current_apt["name"] = apt_name
                            if apt_city and not current_apt.get("city"):
                                current_apt["city"] = apt_city
                            if apt_state and not current_apt.get("state"):
                                current_apt["state"] = apt_state

                # 3. If row HAS fuel rates, add FBO to current_apt
                elif row_fuels:
                    first_cell_text = cells_text[0] if cells_text else ""
                    raw_row_joined = "".join("".join(c) for c in row)

                    # Check if this row also contains a new airport header
                    cand_row_icao = None
                    m_link = re.search(r'href=["\']?(?:https?://[^/"\'>]+)?/airport/([A-Za-z0-9]{3,5})(?:/|["\'\s>])', raw_row_joined)
                    if m_link and m_link.group(1).upper() not in ('FUEL', 'PRICE', 'LOCAL', 'STATE', 'AIRNAV', 'UPDATE') and m_link.group(1).lower() not in NON_FBO_SLUGS:
                        cand_row_icao = m_link.group(1).upper()
                    else:
                        m_row_apt = re.search(r'\b([A-Z0-9]{3,5})\b(?:\s+([0-9]+(?:\.[0-9]+)?)\s*(N|NNE|NE|ENE|E|ESE|SE|SSE|S|SSW|SW|WSW|W|WNW|NW|NNW))?', first_cell_text)
                        if m_row_apt and m_row_apt.group(1).lower() not in NON_FBO_SLUGS and m_row_apt.group(1).upper() not in ('FUEL', 'PRICE', 'LOCAL', 'STATE', 'AIRNAV', 'UPDATE', 'TABLE', 'GUARANTEED', 'AIRBOSS', 'SS', 'FS'):
                            if re.search(r',\s*[A-Z]{2}\b', full_row_str) or 'airport' in full_row_str.lower() or m_row_apt.group(2):
                                cand_row_icao = m_row_apt.group(1).upper()

                    if cand_row_icao and (current_apt is None or current_apt.get("icao") != cand_row_icao):
                        clean_faa = cand_row_icao[1:] if (cand_row_icao.startswith("K") and len(cand_row_icao) == 4 and not cand_row_icao[1:].isdigit()) else cand_row_icao
                        m_dist = re.search(r'([0-9]+(?:\.[0-9]+)?)\s*(N|NNE|NE|ENE|E|ESE|SE|SSE|S|SSW|SW|WSW|W|WNW|NW|NNW)\b', first_cell_text)
                        dist_val = float(m_dist.group(1)) if m_dist else None
                        bearing_val = m_dist.group(2) if m_dist else None

                        apt_name = clean_text(re.sub(r'^\s*' + re.escape(cand_row_icao) + r'\b', '', first_cell_text, flags=re.IGNORECASE))
                        if dist_val is not None and bearing_val:
                            dist_int = int(dist_val) if dist_val.is_integer() else dist_val
                            apt_name = clean_text(re.sub(r'^\s*' + re.escape(str(dist_int)) + r'\s+' + re.escape(bearing_val) + r'\b', '', apt_name, flags=re.IGNORECASE))
                            apt_name = clean_text(re.sub(r'^\s*' + re.escape(str(dist_val)) + r'\s+' + re.escape(bearing_val) + r'\b', '', apt_name, flags=re.IGNORECASE))

                        if cand_row_icao not in airports_dict:
                            current_apt = {
                                "icao": cand_row_icao,
                                "faa": clean_faa,
                                "name": apt_name or f"{cand_row_icao} Airport",
                                "city": "",
                                "state": "",
                                "distance_nm": dist_val,
                                "bearing": bearing_val,
                                "fbos": [],
                                "best_price": None,
                                "primary_fuel": "None",
                                "fuels_available": [],
                                "last_updated": now_date,
                                "fetched_at": now_iso,
                                "source": "Regional Fuel Feed"
                            }
                            airports_dict[cand_row_icao] = current_apt
                        else:
                            current_apt = airports_dict[cand_row_icao]
                            if dist_val is not None:
                                current_apt["distance_nm"] = dist_val
                                current_apt["bearing"] = bearing_val
                            if apt_name and (not current_apt.get("name") or current_apt["name"].endswith("Airport")):
                                current_apt["name"] = apt_name
                    elif current_apt is None:
                        current_apt = {
                            "icao": source_ident,
                            "faa": source_ident[1:] if (source_ident.startswith("K") and len(source_ident) == 4 and not source_ident[1:].isdigit()) else source_ident,
                            "name": f"{source_ident} Airport",
                            "city": "",
                            "state": "",
                            "distance_nm": None,
                            "bearing": None,
                            "fbos": [],
                            "best_price": None,
                            "primary_fuel": "None",
                            "fuels_available": [],
                            "last_updated": now_date,
                            "fetched_at": now_iso,
                            "source": "Regional Fuel Feed"
                        }
                        airports_dict[source_ident] = current_apt

                    first_cell_raw = "".join(row[0]) if row and len(row) > 0 else ""
                    first_cell_text = cells_text[0] if cells_text else ""
                    fbo_name = "Airport Fuel Facility"
                    fbo_brand = ""

                    FUEL_BRANDS = ('Titan', 'World Fuel Services', 'World Fuel', 'AVFUEL', 'Avfuel', 'Phillips 66', 'Shell', 'Epic', 'Chevron', 'ExxonMobil', 'Conoco', 'Total', 'AirBP', 'BP', 'independent')
                    FBO_CHAINS = ('Atlantic Aviation', 'Atlantic', 'Signature Aviation', 'Signature', 'Million Air', 'Tac Air', 'Jet Aviation', 'Ross Aviation', 'Cutter Aviation', 'Modern Aviation', 'Sheltair')

                    if len(row) > 1:
                        brand_cell_raw = "".join(row[1])
                        brand_cell_text = clean_text(brand_cell_raw)
                        for brand_name in FUEL_BRANDS:
                            if brand_name.lower() in brand_cell_text.lower():
                                fbo_brand = brand_name
                                break
                        if not fbo_brand and brand_cell_text:
                            if len(brand_cell_text) <= 30 and not any(dash in brand_cell_text for dash in ('---', '--', 'n/a')):
                                fbo_brand = brand_cell_text

                    if not fbo_brand:
                        for brand_name in FUEL_BRANDS:
                            if brand_name.lower() in full_row_str.lower():
                                fbo_brand = brand_name
                                break

                    # Priority 1: If there is an anchor tag in the first cell linking to /airport/{ICAO}/{SLUG} or /airport/...
                    m_fbo_link = re.search(r'<a\s+[^>]*href=["\'](?:https?://[^/]+)?/airport/[^/]+/([A-Za-z0-9_\-]+)["\'][^>]*>([\s\S]*?)</a>', first_cell_raw, re.IGNORECASE)
                    if m_fbo_link and m_fbo_link.group(1).lower() not in NON_FBO_SLUGS:
                        cand = clean_text(re.sub(r'<[^>]+>', '', m_fbo_link.group(2)))
                        if cand and "more info" not in cand.lower() and len(cand) > 2:
                            fbo_name = cand

                    # Priority 2: Text cleaning
                    if fbo_name == "Airport Fuel Facility" or fbo_name.lower() in ('independent', 'titan', 'avfuel', 'world fuel'):
                        cand_fbo_name = first_cell_text
                        if cand_fbo_name:
                            cand_fbo_name = re.sub(r'\b' + re.escape(current_apt["icao"]) + r'\b', '', cand_fbo_name)
                            if current_apt.get("distance_nm") and current_apt.get("bearing"):
                                cand_fbo_name = re.sub(r'\b\d+\s+' + re.escape(current_apt["bearing"]) + r'\b', '', cand_fbo_name)
                            # Strip auxiliary fuel supplier words
                            for b in ('independent', 'Titan', 'World Fuel Services', 'World Fuel', 'AVFUEL', 'Avfuel', 'Phillips 66', 'Shell', 'Epic', 'Chevron', 'ExxonMobil'):
                                cand_fbo_name = re.sub(r'\b' + re.escape(b) + r'\b', '', cand_fbo_name, flags=re.IGNORECASE)
                            cand_fbo_name = clean_text(cand_fbo_name)

                            if len(cand_fbo_name) > 2 and not any(k in cand_fbo_name.lower() for k in ('fuel', 'price', 'update', 'select', 'guaranteed', 'airboss')):
                                fbo_name = cand_fbo_name
                            else:
                                for chain in FBO_CHAINS:
                                    if chain.lower() in first_cell_text.lower():
                                        fbo_name = chain
                                        break
                                if fbo_name == "Airport Fuel Facility" and current_apt.get("name") and not current_apt["fbos"]:
                                    fbo_name = current_apt["name"]

                    # Deduplicate repeated name phrases (e.g. "Signature Aviation (Terminal 4) Signature Aviation (Terminal 4)")
                    words = fbo_name.split()
                    if len(words) >= 4 and len(words) % 2 == 0:
                        mid = len(words) // 2
                        if words[:mid] == words[mid:]:
                            fbo_name = " ".join(words[:mid])

                    # Extract quote timestamp or guarantee/airboss flags
                    quote_date = None
                    m_date = re.search(r'\b([0-9]{1,2}-[A-Za-z]{3}(?:-[0-9]{2,4})?|[0-9]{1,2}/[0-9]{1,2}/[0-9]{2,4})\b', full_row_str)
                    if m_date and self._is_valid_date_str(m_date.group(1)):
                        quote_date = m_date.group(1)

                    notes_parts = []
                    if fbo_brand:
                        notes_parts.append(fbo_brand)
                    if 'guaranteed' in full_row_str.lower():
                        notes_parts.append("Guaranteed Price")
                    if 'airboss' in full_row_str.lower():
                        notes_parts.append("Airboss")
                    if quote_date:
                        notes_parts.append(f"Quote: {quote_date}")

                    notes = " • ".join(notes_parts) if notes_parts else "Retail FBO Fuel & Line Services"

                    fbo_entry = {
                        "name": fbo_name,
                        "brand": fbo_brand,
                        "phone": "N/A",
                        "notes": notes,
                        "quote_date": quote_date,
                        "fuels": row_fuels
                    }
                    current_apt["fbos"].append(fbo_entry)

        # 3. Regex Fallback Parser for raw HTML blocks if table parsing found 0 airports
        if not airports_dict:
            airports_dict = self._extract_local_airports_regex(html_content, source_airport=source_ident)

        # 4. Finalize all airport objects: best_price, primary_fuel, fuels_available
        airports_list = []
        target_airport_obj = None

        for icao_key, apt in airports_dict.items():
            ll_prices = []
            piston_prices = []
            fuels_set = set()

            for fbo in apt.get("fbos", []):
                for f_key, f_data in fbo.get("fuels", {}).items():
                    if isinstance(f_data, dict):
                        ftype = f_data.get("type")
                        pval = f_data.get("price")
                        if ftype and pval:
                            fuels_set.add(ftype)
                            if ftype not in ("Jet-A", "SAF"):
                                piston_prices.append(pval)
                                if ftype == "100LL":
                                    ll_prices.append(pval)

            best_pool = ll_prices or piston_prices
            apt["best_price"] = min(best_pool) if best_pool else None
            apt["fuels_available"] = sorted(list(fuels_set))
            if "100LL" in fuels_set:
                apt["primary_fuel"] = "100LL"
            elif piston_prices:
                piston_only = [f for f in apt["fuels_available"] if f not in ("Jet-A", "SAF")]
                apt["primary_fuel"] = piston_only[0] if piston_only else "None"
            else:
                apt["primary_fuel"] = "None"

            airports_list.append(apt)

            if source_ident:
                if icao_key == source_ident or apt.get("faa") == source_ident:
                    target_airport_obj = apt
                elif source_ident.startswith("K") and icao_key == source_ident[1:]:
                    target_airport_obj = apt
                elif not source_ident.startswith("K") and icao_key == ("K" + source_ident):
                    target_airport_obj = apt

        if not target_airport_obj and airports_list:
            target_airport_obj = airports_list[0]

        # Derive radius_miles if not parsed from title/header
        if radius_miles is None:
            all_distances = [apt["distance_nm"] for apt in airports_list if apt.get("distance_nm") is not None]
            if all_distances:
                import math
                radius_miles = int(math.ceil(max(all_distances)))
            else:
                radius_miles = 45

        return {
            "success": len(airports_list) > 0,
            "source_airport": source_ident,
            "radius_miles": radius_miles,
            "count": len(airports_list),
            "fetched_at": now_iso,
            "airports": airports_list,
            "target": target_airport_obj
        }

    def _extract_local_airports_regex(self, html_content, source_airport=None):
        """Fallback regex extractor for unstructured or non-table local fuel HTML."""
        airports_dict = {}
        now_date = time.strftime("%Y-%m-%d")
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

        # Match airport anchor tags /airport/([A-Z0-9]{3,5})
        matches = list(re.finditer(r'<a\s+[^>]*href=["\'](?:https?://[^/]+)?/airport/([A-Za-z0-9]{3,5})["\'][^>]*>([\s\S]*?)</a>', html_content, re.IGNORECASE))
        if not matches:
            return airports_dict

        seen_icaos = []
        for m in matches:
            ident = m.group(1).upper().strip()
            if ident not in NON_FBO_SLUGS and ident not in ('LOCAL', 'FUEL', 'AIRNAV', 'UPDATE') and ident not in seen_icaos:
                seen_icaos.append(ident)

        for i, icao in enumerate(seen_icaos):
            # Extract text chunk for this airport
            start_pos = html_content.find(f"/airport/{icao}")
            end_pos = html_content.find(f"/airport/{seen_icaos[i+1]}") if i + 1 < len(seen_icaos) else len(html_content)
            chunk = html_content[start_pos:end_pos]

            m_dist = re.search(r'([0-9]+(?:\.[0-9]+)?)\s*(N|NNE|NE|ENE|E|ESE|SE|SSE|S|SSW|SW|WSW|W|WNW|NW|NNW)\b', chunk)
            dist_val = float(m_dist.group(1)) if m_dist else None
            bearing_val = m_dist.group(2) if m_dist else None

            m_name = re.search(r'<b>([^<]+)</b>', chunk)
            apt_name = clean_text(m_name.group(1)) if m_name else f"{icao} Airport"

            m_loc = re.search(r'([A-Za-z\s.]+),\s*([A-Z]{2})\b', chunk)
            apt_city = clean_text(m_loc.group(1)) if m_loc else ""
            apt_state = m_loc.group(2).upper() if m_loc else ""

            fuels = self._extract_fuels_from_text_or_table(chunk)
            fbo_name = "Airport Fuel Facility"
            for brand in ('Titan', 'World Fuel', 'AVFUEL', 'Phillips 66', 'Shell', 'Epic', 'Chevron', 'ExxonMobil', 'independent'):
                if brand.lower() in chunk.lower():
                    fbo_name = f"{brand} Fuel Island"
                    break

            fbos = []
            if fuels:
                fbos.append({
                    "name": fbo_name,
                    "phone": "N/A",
                    "notes": "Retail FBO Fuel Feed",
                    "fuels": fuels
                })

            clean_faa = icao[1:] if (icao.startswith("K") and len(icao) == 4 and not icao[1:].isdigit()) else icao
            airports_dict[icao] = {
                "icao": icao,
                "faa": clean_faa,
                "name": apt_name,
                "city": apt_city,
                "state": apt_state,
                "distance_nm": dist_val,
                "bearing": bearing_val,
                "fbos": fbos,
                "best_price": None,
                "primary_fuel": "None",
                "fuels_available": [],
                "last_updated": now_date,
                "fetched_at": now_iso,
                "source": "Regional Fuel Feed"
            }

        return airports_dict

    @staticmethod
    def _matches_ident(apt, ident):
        if not isinstance(apt, dict):
            return False
        cands = {
            (apt.get("icao") or "").upper().strip(),
            (apt.get("faa") or "").upper().strip(),
        }
        alts = {ident}
        if ident.startswith("K") and len(ident) == 4:
            alts.add(ident[1:])
        elif len(ident) == 3:
            alts.add("K" + ident)
        return bool(cands & alts)

    @staticmethod
    def _catalog_faa_reports_fuel(ident):
        """Return catalog faa_reports_fuel bool when available, else None."""
        try:
            try:
                from . import core
            except ImportError:
                import core
            apt = core.find_catalog_airport(ident, directory=core.DATA_DIR)
            if isinstance(apt, dict) and "faa_reports_fuel" in apt:
                return bool(apt.get("faa_reports_fuel"))
        except Exception:
            pass
        return None

    def fetch_local_fuel_prices(
        self, airport_code, force_refresh=False, use_cache=True, faa_reports_fuel=None
    ):
        """
        Fetch fuel pricing for the given airport and all airports within its local search radius
        using cache-first lookup, singleflight coalescing, and guarded AirNav requests.
        """
        clean_ident = airport_code.strip().upper()

        # 1. Cache-first lookup (0 AirNav requests when fresh!)
        if use_cache and not force_refresh:
            cached_target = self.get_from_cache(clean_ident, allow_expired=False)
            if cached_target:
                self.guard.record_cache_hit()
                cached_target["from_cache"] = True
                return {
                    "success": True,
                    "status": "ok",
                    "source_airport": clean_ident,
                    "radius_miles": 0,
                    "count": 1,
                    "fetched_at": cached_target.get("fetched_at"),
                    "data": cached_target,
                    "airports": [cached_target],
                    "target": cached_target,
                    "fallback": False,
                    "from_cache": True,
                }

        # 2. Singleflight-guarded upstream fetch
        with self.guard.singleflight(f"local:{clean_ident}") as (is_leader, waited):
            if waited and use_cache:
                waited_entry = self.get_cache_entry(clean_ident)
                if waited_entry and (
                    (not force_refresh and not waited_entry["is_expired"])
                    or (force_refresh and waited_entry["age_seconds"] < 30.0)
                ):
                    self.guard.record_cache_hit()
                    cached_target = waited_entry["data"]
                    cached_target["from_cache"] = True
                    return {
                        "success": True,
                        "status": "ok",
                        "source_airport": clean_ident,
                        "radius_miles": 0,
                        "count": 1,
                        "fetched_at": cached_target.get("fetched_at"),
                        "data": cached_target,
                        "airports": [cached_target],
                        "target": cached_target,
                        "fallback": False,
                        "from_cache": True,
                    }

            try:
                html_content = self.fetch_local_fuel_html(clean_ident)
                parsed = self.parse_local_fuel_html(html_content, source_airport=clean_ident)
                if parsed and parsed.get("airports"):
                    parsed["from_cache"] = False
                    if use_cache:
                        for apt in parsed["airports"]:
                            apt_ident = (apt.get("icao") or apt.get("faa") or "").upper().strip()
                            if apt_ident:
                                self.save_to_cache(apt_ident, apt)

                    # Ensure target airport itself is cached (negatively or via single lookup if absent)
                    target_present = any(self._matches_ident(a, clean_ident) for a in parsed["airports"])
                    if not target_present:
                        has_faa_fuel = (
                            bool(faa_reports_fuel)
                            if faa_reports_fuel is not None
                            else self._catalog_faa_reports_fuel(clean_ident)
                        )
                        single = None
                        if has_faa_fuel is not False:
                            try:
                                single = self.get_airport_fuel(clean_ident, force_refresh=force_refresh)
                            except (AirNavGuardBlocked, AirNavUpstreamStatusError):
                                single = None
                            except Exception:
                                single = None

                        if single and (single.get("fbos") or single.get("best_price") is not None):
                            parsed["airports"].insert(0, single)
                            parsed["target"] = single
                            parsed["count"] = len(parsed["airports"])
                        else:
                            neg_rec = self._build_negative_record(clean_ident)
                            if isinstance(single, dict) and single.get("known_fbos"):
                                neg_rec["known_fbos"] = single["known_fbos"]
                            if use_cache:
                                self.save_to_cache(clean_ident, neg_rec, negative=True)
                            parsed["airports"].insert(0, neg_rec)
                            parsed["target"] = neg_rec
                            parsed["count"] = len(parsed["airports"])

                    return parsed
            except (AirNavGuardBlocked, AirNavUpstreamStatusError) as blocked_err:
                if use_cache:
                    cached_stale = self.get_from_cache(clean_ident, allow_expired=True)
                    if cached_stale:
                        self.guard.record_stale_fallback()
                        cached_stale["from_cache"] = True
                        cached_stale["_stale_fallback"] = True
                        cached_stale["stale_reason"] = str(blocked_err)
                        return {
                            "success": True,
                            "status": "ok",
                            "source_airport": clean_ident,
                            "radius_miles": 0,
                            "count": 1,
                            "fetched_at": cached_stale.get("fetched_at"),
                            "data": cached_stale,
                            "airports": [cached_stale],
                            "target": cached_stale,
                            "fallback": True,
                            "from_cache": True,
                            "stale_fallback": True,
                            "stale_reason": str(blocked_err),
                        }
                raise
            except Exception as e:
                if use_cache and not force_refresh:
                    cached_stale = self.get_from_cache(clean_ident, allow_expired=True)
                    if cached_stale:
                        self.guard.record_stale_fallback()
                        cached_stale["from_cache"] = True
                        cached_stale["_stale_fallback"] = True
                        cached_stale["stale_reason"] = str(e)
                        return {
                            "success": True,
                            "status": "ok",
                            "source_airport": clean_ident,
                            "radius_miles": 0,
                            "count": 1,
                            "fetched_at": cached_stale.get("fetched_at"),
                            "data": cached_stale,
                            "airports": [cached_stale],
                            "target": cached_stale,
                            "fallback": True,
                            "from_cache": True,
                            "stale_fallback": True,
                            "stale_reason": str(e),
                        }
                try:
                    single = self.get_airport_fuel(clean_ident, force_refresh=force_refresh)
                    if single:
                        now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                        return {
                            "success": True,
                            "status": "ok",
                            "source_airport": clean_ident,
                            "radius_miles": 0,
                            "count": 1,
                            "fetched_at": single.get("fetched_at") or now_iso,
                            "data": single,
                            "airports": [single],
                            "target": single,
                            "fallback": True,
                            "from_cache": single.get("from_cache", False),
                            "stale_fallback": bool(single.get("_stale_fallback")),
                            "stale_reason": single.get("stale_reason"),
                        }
                except Exception:
                    pass
                raise

            # Local fuel HTML had 0 airports (e.g. empty form); fall back once to single airport
            try:
                single = self.get_airport_fuel(clean_ident, force_refresh=force_refresh)
                if single:
                    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                    return {
                        "success": True,
                        "status": "ok",
                        "source_airport": clean_ident,
                        "radius_miles": 0,
                        "count": 1,
                        "fetched_at": single.get("fetched_at") or now_iso,
                        "data": single,
                        "airports": [single],
                        "target": single,
                        "fallback": True,
                        "from_cache": single.get("from_cache", False),
                        "stale_fallback": bool(single.get("_stale_fallback")),
                        "stale_reason": single.get("stale_reason"),
                    }
            except (AirNavGuardBlocked, AirNavUpstreamStatusError):
                raise
            except Exception:
                pass

        return None

    def batch_get_fuel(self, icaos, delay=None, force_refresh=False):
        """
        Fetch fuel data for multiple ICAOs in sequential batches with polite throttling.
        """
        if delay is not None:
            old_delay = self.request_delay
            self.request_delay = delay

        results = {}
        for icao in icaos:
            try:
                data = self.get_airport_fuel(icao, force_refresh=force_refresh)
                if data:
                    results[icao.upper()] = data
            except Exception as e:
                results[icao.upper()] = {
                    "icao": icao.upper(),
                    "error": str(e),
                    "fbos": [],
                    "best_price": None,
                    "fuels_available": [],
                    "primary_fuel": "None"
                }

        if delay is not None:
            self.request_delay = old_delay

        return results


# CLI Interface for testing / manual querying
if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="AirNav Aviation Fuel Scraper Client")
    parser.add_argument("icaos", nargs="+", help="One or more airport ICAO codes (e.g. KSQL KPAO KHAF)")
    parser.add_argument("--local", action="store_true", help="Fetch all fuel prices within 45-mile radius (fuel/local.html)")
    parser.add_argument("--no-cache", dest="force_refresh", action="store_true", help="Bypass local cache")
    args = parser.parse_args()

    client = AirNavClient()
    print(f"📡 Querying fuel data for {len(args.icaos)} airport(s)...")
    for ident in args.icaos:
        try:
            if args.local:
                res = client.fetch_local_fuel_prices(ident, force_refresh=args.force_refresh)
            else:
                res = client.get_airport_fuel(ident, force_refresh=args.force_refresh)
            print(json.dumps(res, indent=2))
        except Exception as err:
            print(f"❌ Error fetching {ident}: {err}", file=sys.stderr)

