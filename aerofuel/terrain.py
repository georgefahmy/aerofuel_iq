#!/usr/bin/env python3
"""
terrain.py
100% Python stdlib offline US terrain DEM grid builder, loader, leg sampler,
and combined Terrain + FAA SUA pass pathfinder for AvGas Map (Phase D2).

Data source: AWS Open Data Terrarium Zoom-6 PNG tiles (s3.amazonaws.com).
Zero external imaging or geospatial dependencies (no PIL/numpy/shapely).
"""

from __future__ import annotations

import argparse
import array
from concurrent.futures import ThreadPoolExecutor
import gzip
import heapq
import logging
import math
import os
import struct
import sys
import tempfile
import threading
import urllib.request
import zlib
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

logger = logging.getLogger(__name__)

try:
    from .airnav_client import (
        _read_response_bounded,
        _urlopen_with_ssl_fallback,
        validate_allowed_https_url,
    )
    from .build_airport_database import DATA_DIR
    from .faa_sua import (
        _dp_simplify_open,
        _get_sua_bbox,
        _haversine_nm,
        _point_in_ring_xy,
        _point_in_sua,
        _point_line_dist_sq,
        find_intersecting_suas,
        route_leg_around_suas,
        segment_intersects_ring,
    )
except ImportError:
    from airnav_client import (
        _read_response_bounded,
        _urlopen_with_ssl_fallback,
        validate_allowed_https_url,
    )
    from build_airport_database import DATA_DIR
    from faa_sua import (
        _dp_simplify_open,
        _get_sua_bbox,
        _haversine_nm,
        _point_in_ring_xy,
        _point_in_sua,
        _point_line_dist_sq,
        find_intersecting_suas,
        route_leg_around_suas,
        segment_intersects_ring,
    )

TERRAIN_FILENAME = "us_terrain_grid.bin.gz"
NA_TERRAIN_GRID_FILE = "na_terrain_grid.bin.gz"
TERRAIN_MAGIC = b"AFDEM001"
TERRAIN_HEADER_STRUCT = struct.Struct("<8sHHHHffff")  # 32 bytes
GRID_ROWS = 780
GRID_COLS = 1770
GRID_MIN_LAT = 24.0
GRID_MAX_LAT = 50.0
GRID_MIN_LON = -125.0
GRID_MAX_LON = -66.0

# North America + Alaska 2-arcmin grid (30 cells/deg): 1,440 x 3,600 uint16 = 10.37 MB RAM
NA_CELLS_PER_DEG = 30
NA_GRID_MIN_LAT = 24.0
NA_GRID_MAX_LAT = 72.0
NA_GRID_MIN_LON = -172.0
NA_GRID_MAX_LON = -52.0
NA_GRID_ROWS = int(round((NA_GRID_MAX_LAT - NA_GRID_MIN_LAT) * NA_CELLS_PER_DEG))  # 1440
NA_GRID_COLS = int(round((NA_GRID_MAX_LON - NA_GRID_MIN_LON) * NA_CELLS_PER_DEG))  # 3600

TERRARIUM_ZOOM = 6
TERRARIUM_URL_TEMPLATE = "https://s3.amazonaws.com/elevation-tiles-prod/terrarium/6/{x}/{y}.png"
ALLOWED_TERRAIN_HOSTS = frozenset({"s3.amazonaws.com"})
CONUS_Z6_X_RANGE = range(9, 21)   # x = 9..20 (12 tiles)
CONUS_Z6_Y_RANGE = range(21, 28)  # y = 21..27 (7 tiles) -> 84 tiles total
NA_Z6_X_RANGE = range(1, 23)      # x = 1..22 (22 tiles)
NA_Z6_Y_RANGE = range(13, 28)     # y = 13..27 (15 tiles) -> 330 tiles total
MAX_TILE_BYTES = 4 * 1024 * 1024  # 4 MB cap per PNG tile
TERRAIN_USER_AGENT = "AvGas-Map/4.11"
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_METERS_TO_FEET = 3.28084

# Thread-safe in-memory cache keyed by (abs_path, mtime_ns, size)
_TERRAIN_CACHE_LOCK = threading.Lock()
_TERRAIN_CACHE_KEY: Optional[Tuple[str, int, int]] = None
_TERRAIN_CACHE_GRID: Optional["TerrainGrid"] = None


def get_na_terrain_grid_path(data_dir: Optional[str] = None) -> str:
    """Return path to <data_dir>/na_terrain_grid.bin.gz."""
    resolved = data_dir or DATA_DIR
    return os.path.join(resolved, NA_TERRAIN_GRID_FILE)


def get_terrain_grid_path(data_dir: Optional[str] = None, *, prefer_na: bool = False) -> str:
    """
    Return terrain DEM grid path inside `data_dir`.
    When `prefer_na=True`, returns <data_dir>/na_terrain_grid.bin.gz if present,
    falling back to <data_dir>/us_terrain_grid.bin.gz.
    """
    resolved = data_dir or DATA_DIR
    if prefer_na:
        na_path = os.path.join(resolved, NA_TERRAIN_GRID_FILE)
        if os.path.isfile(na_path):
            return na_path
    return os.path.join(resolved, TERRAIN_FILENAME)


def clear_terrain_cache() -> None:
    """Clear the in-memory terrain DEM grid cache."""
    global _TERRAIN_CACHE_KEY, _TERRAIN_CACHE_GRID
    with _TERRAIN_CACHE_LOCK:
        _TERRAIN_CACHE_KEY = None
        _TERRAIN_CACHE_GRID = None


# ---------------------------------------------------------------------------
# Pure-Python stdlib 8-bit RGB/RGBA PNG decoder (filters 0..4)
# ---------------------------------------------------------------------------

def _decode_png_rgb(raw_bytes: bytes) -> Tuple[int, int, bytes]:
    """
    Decode a standard non-interlaced 8-bit RGB (color_type=2) or RGBA (color_type=6)
    PNG image into (width, height, rgb_bytes) using 100% Python stdlib.
    Supports all 5 PNG scanline filters: 0=None, 1=Sub, 2=Up, 3=Average, 4=Paeth.
    """
    if not isinstance(raw_bytes, (bytes, bytearray, memoryview)):
        raise ValueError("PNG input must be bytes-like.")
    buf = memoryview(raw_bytes)
    n_bytes = len(buf)
    if n_bytes < 33 or bytes(buf[:8]) != _PNG_SIGNATURE:
        raise ValueError("Invalid PNG signature.")

    width = 0
    height = 0
    bit_depth = 0
    color_type = -1
    saw_ihdr = False
    idat_parts: List[bytes] = []

    pos = 8
    while pos + 12 <= n_bytes:
        chunk_len, chunk_type = struct.unpack_from(">I4s", buf, pos)
        data_start = pos + 8
        data_end = data_start + chunk_len
        if data_end + 4 > n_bytes:
            raise ValueError("Truncated PNG chunk.")

        if chunk_type == b"IHDR":
            if chunk_len != 13:
                raise ValueError("Invalid PNG IHDR chunk length.")
            (
                width,
                height,
                bit_depth,
                color_type,
                compression,
                filter_method,
                interlace,
            ) = struct.unpack_from(">IIBBBBB", buf, data_start)
            if width <= 0 or height <= 0:
                raise ValueError("Invalid PNG dimensions.")
            if bit_depth != 8:
                raise ValueError(f"Unsupported PNG bit depth: {bit_depth} (expected 8).")
            if color_type not in (2, 6):
                raise ValueError(f"Unsupported PNG color type: {color_type} (expected 2=RGB or 6=RGBA).")
            if compression != 0 or filter_method != 0:
                raise ValueError("Unsupported PNG compression or filter method.")
            if interlace != 0:
                raise ValueError("Interlaced PNGs are not supported.")
            saw_ihdr = True
        elif chunk_type == b"IDAT":
            idat_parts.append(bytes(buf[data_start:data_end]))
        elif chunk_type == b"IEND":
            break

        pos = data_end + 4

    if not saw_ihdr or not idat_parts:
        raise ValueError("PNG missing IHDR or IDAT chunks.")

    raw_scanlines = zlib.decompress(b"".join(idat_parts))
    bpp = 3 if color_type == 2 else 4
    stride = width * bpp
    expected_len = height * (1 + stride)
    if len(raw_scanlines) < expected_len:
        raise ValueError(
            f"Decompressed PNG data too short: got {len(raw_scanlines)}, expected {expected_len}."
        )

    rgb_out = bytearray(width * height * 3)
    prev = bytearray(stride)
    out_pos = 0
    src_pos = 0

    for _y in range(height):
        filt = raw_scanlines[src_pos]
        line = raw_scanlines[src_pos + 1 : src_pos + 1 + stride]
        src_pos += 1 + stride
        recon = bytearray(stride)

        if filt == 0:
            recon[:] = line
        elif filt == 1:
            for i in range(bpp):
                recon[i] = line[i]
            for i in range(bpp, stride):
                recon[i] = (line[i] + recon[i - bpp]) & 0xFF
        elif filt == 2:
            for i in range(stride):
                recon[i] = (line[i] + prev[i]) & 0xFF
        elif filt == 3:
            for i in range(bpp):
                recon[i] = (line[i] + (prev[i] >> 1)) & 0xFF
            for i in range(bpp, stride):
                recon[i] = (line[i] + ((recon[i - bpp] + prev[i]) >> 1)) & 0xFF
        elif filt == 4:
            for i in range(bpp):
                recon[i] = (line[i] + prev[i]) & 0xFF
            for i in range(bpp, stride):
                a = recon[i - bpp]
                b = prev[i]
                c = prev[i - bpp]
                p = a + b - c
                pa = p - a
                if pa < 0:
                    pa = -pa
                pb = p - b
                if pb < 0:
                    pb = -pb
                pc = p - c
                if pc < 0:
                    pc = -pc
                if pa <= pb and pa <= pc:
                    pr = a
                elif pb <= pc:
                    pr = b
                else:
                    pr = c
                recon[i] = (line[i] + pr) & 0xFF
        else:
            raise ValueError(f"Unsupported PNG scanline filter type: {filt}")

        if bpp == 3:
            rgb_out[out_pos : out_pos + stride] = recon
            out_pos += stride
        else:
            for px in range(0, stride, 4):
                rgb_out[out_pos] = recon[px]
                rgb_out[out_pos + 1] = recon[px + 1]
                rgb_out[out_pos + 2] = recon[px + 2]
                out_pos += 3

        prev = recon

    return width, height, bytes(rgb_out)


# ---------------------------------------------------------------------------
# TerrainGrid class & binary gzipped loader/builder
# ---------------------------------------------------------------------------

class TerrainGrid:
    """
    Compact 2D uint16 feet-MSL max-elevation terrain grid.
    Row 0 corresponds to `min_lat` (south-to-north); Col 0 corresponds to `min_lon` (west-to-east).
    Flat index: `idx = r * cols + c`.
    """

    __slots__ = (
        "rows",
        "cols",
        "min_lat",
        "max_lat",
        "min_lon",
        "max_lon",
        "data",
        "lat_step",
        "lon_step",
        "inv_lat_step",
        "inv_lon_step",
        "_source_path",
        "_mtime_ns",
        "_size_bytes",
    )

    def __init__(
        self,
        rows: int,
        cols: int,
        min_lat: float,
        max_lat: float,
        min_lon: float,
        max_lon: float,
        data: Sequence[int],
        *,
        source_path: Optional[str] = None,
        mtime_ns: int = 0,
        size_bytes: int = 0,
    ) -> None:
        self.rows = int(rows)
        self.cols = int(cols)
        self.min_lat = float(min_lat)
        self.max_lat = float(max_lat)
        self.min_lon = float(min_lon)
        self.max_lon = float(max_lon)
        if self.rows <= 0 or self.cols <= 0:
            raise ValueError("TerrainGrid rows and cols must be positive.")
        if self.max_lat <= self.min_lat or self.max_lon <= self.min_lon:
            raise ValueError("TerrainGrid bounds must satisfy max > min.")
        if isinstance(data, array.array) and data.typecode == "H":
            arr = data
        else:
            arr = array.array("H", (max(0, min(65535, int(v))) for v in data))
        if len(arr) != self.rows * self.cols:
            raise ValueError(
                f"TerrainGrid data length mismatch: got {len(arr)}, expected {self.rows * self.cols}."
            )
        self.data = arr
        self.lat_step = (self.max_lat - self.min_lat) / self.rows
        self.lon_step = (self.max_lon - self.min_lon) / self.cols
        self.inv_lat_step = self.rows / (self.max_lat - self.min_lat)
        self.inv_lon_step = self.cols / (self.max_lon - self.min_lon)
        self._source_path = source_path
        self._mtime_ns = int(mtime_ns)
        self._size_bytes = int(size_bytes)

    def fingerprint(self) -> Tuple[Any, ...]:
        """Lightweight deterministic fingerprint for route LRU cache keying."""
        if self._source_path:
            return ("file", self._source_path, self._mtime_ns, self._size_bytes)
        return (
            "mem",
            id(self),
            self.rows,
            self.cols,
            self.min_lat,
            self.max_lat,
            self.min_lon,
            self.max_lon,
            zlib.crc32(self.data.tobytes()),
        )

    def index_for(self, lat: float, lon: float) -> Optional[Tuple[int, int]]:
        """Return (row, col) for (lat, lon), or None if outside grid bounds."""
        if lat < self.min_lat or lat > self.max_lat or lon < self.min_lon or lon > self.max_lon:
            return None
        r = int((lat - self.min_lat) * self.inv_lat_step)
        if r >= self.rows:
            r = self.rows - 1
        elif r < 0:
            r = 0
        c = int((lon - self.min_lon) * self.inv_lon_step)
        if c >= self.cols:
            c = self.cols - 1
        elif c < 0:
            c = 0
        return (r, c)

    def sample_point_ft(self, lat: float, lon: float) -> Optional[int]:
        """Return max terrain elevation in feet MSL at (lat, lon), or None if outside bounds."""
        if lat < self.min_lat or lat > self.max_lat or lon < self.min_lon or lon > self.max_lon:
            return None
        r = int((lat - self.min_lat) * self.inv_lat_step)
        if r >= self.rows:
            r = self.rows - 1
        c = int((lon - self.min_lon) * self.inv_lon_step)
        if c >= self.cols:
            c = self.cols - 1
        return int(self.data[r * self.cols + c])

    def sample_rect_max_ft(
        self,
        lat_lo: float,
        lat_hi: float,
        lon_lo: float,
        lon_hi: float,
    ) -> Optional[int]:
        """Return the max terrain elevation (ft MSL) over all grid cells intersecting a lat/lon box."""
        if lat_hi < self.min_lat or lat_lo > self.max_lat or lon_hi < self.min_lon or lon_lo > self.max_lon:
            return None
        r0 = int((max(lat_lo, self.min_lat) - self.min_lat) * self.inv_lat_step)
        r1 = int((min(lat_hi, self.max_lat) - self.min_lat) * self.inv_lat_step - 1e-9)
        c0 = int((max(lon_lo, self.min_lon) - self.min_lon) * self.inv_lon_step)
        c1 = int((min(lon_hi, self.max_lon) - self.min_lon) * self.inv_lon_step - 1e-9)
        if r0 < 0:
            r0 = 0
        elif r0 >= self.rows:
            r0 = self.rows - 1
        if r1 < r0:
            r1 = r0
        elif r1 >= self.rows:
            r1 = self.rows - 1
        if c0 < 0:
            c0 = 0
        elif c0 >= self.cols:
            c0 = self.cols - 1
        if c1 < c0:
            c1 = c0
        elif c1 >= self.cols:
            c1 = self.cols - 1

        data = self.data
        cols = self.cols
        best = 0
        for r in range(r0, r1 + 1):
            row_base = r * cols
            row_slice = data[row_base + c0 : row_base + c1 + 1]
            if row_slice:
                rmax = max(row_slice)
                if rmax > best:
                    best = rmax
        return int(best)

    def sample_leg_terrain(
        self,
        lat1: float,
        lon1: float,
        lat2: float,
        lon2: float,
        step_nm: float = 2.0,
    ) -> Dict[str, Any]:
        """
        Sample max terrain elevation along the straight leg (lat1, lon1)->(lat2, lon2).
        Returns {"max_terrain_ft": Optional[int], "peak_lat": Optional[float], "peak_lon": Optional[float]}.
        """
        dist_nm = _haversine_nm(lat1, lon1, lat2, lon2)
        eff_step = max(0.5, float(step_nm))
        steps = max(2, int(math.ceil(dist_nm / eff_step)))
        dlat = lat2 - lat1
        dlon = lon2 - lon1

        max_ft: Optional[int] = None
        peak_lat: Optional[float] = None
        peak_lon: Optional[float] = None

        inv_steps = 1.0 / steps
        for i in range(steps + 1):
            t = i * inv_steps
            la = lat1 + dlat * t
            lo = lon1 + dlon * t
            elev = self.sample_point_ft(la, lo)
            if elev is None:
                continue
            if max_ft is None or elev > max_ft:
                max_ft = elev
                peak_lat = round(la, 5)
                peak_lon = round(lo, 5)

        return {
            "max_terrain_ft": max_ft,
            "peak_lat": peak_lat,
            "peak_lon": peak_lon,
        }

    def sample_leg_interior_max_ft(
        self,
        lat1: float,
        lon1: float,
        lat2: float,
        lon2: float,
        endpoint_exempt_nm: float = 8.0,
        step_nm: float = 2.0,
    ) -> Optional[int]:
        """
        Return the max terrain elevation strictly inside the interior of a leg
        (> endpoint_exempt_nm from both endpoints), or None if no interior sample is in bounds.
        """
        dist_nm = _haversine_nm(lat1, lon1, lat2, lon2)
        if dist_nm <= 2.0 * endpoint_exempt_nm:
            return None
        eff_step = max(0.5, float(step_nm))
        steps = max(4, int(math.ceil(dist_nm / eff_step)))
        t_lo = endpoint_exempt_nm / dist_nm
        t_hi = 1.0 - t_lo
        dlat = lat2 - lat1
        dlon = lon2 - lon1

        max_ft: Optional[int] = None
        inv_steps = 1.0 / steps
        for i in range(1, steps):
            t = i * inv_steps
            if t <= t_lo or t >= t_hi:
                continue
            elev = self.sample_point_ft(lat1 + dlat * t, lon1 + dlon * t)
            if elev is not None and (max_ft is None or elev > max_ft):
                max_ft = elev
        return max_ft

    def sample_path_terrain(
        self,
        path_coords: Sequence[Sequence[float]],
        step_nm: float = 2.0,
    ) -> Dict[str, Any]:
        """Sample max terrain elevation across a multi-segment path [[lat, lon], ...]."""
        if not path_coords:
            return {"max_terrain_ft": None, "peak_lat": None, "peak_lon": None}
        if len(path_coords) == 1:
            la, lo = float(path_coords[0][0]), float(path_coords[0][1])
            elev = self.sample_point_ft(la, lo)
            return {
                "max_terrain_ft": elev,
                "peak_lat": round(la, 5) if elev is not None else None,
                "peak_lon": round(lo, 5) if elev is not None else None,
            }

        max_ft: Optional[int] = None
        peak_lat: Optional[float] = None
        peak_lon: Optional[float] = None
        for i in range(len(path_coords) - 1):
            a = path_coords[i]
            b = path_coords[i + 1]
            seg = self.sample_leg_terrain(
                float(a[0]), float(a[1]), float(b[0]), float(b[1]), step_nm=step_nm
            )
            s_max = seg["max_terrain_ft"]
            if s_max is not None and (max_ft is None or s_max > max_ft):
                max_ft = s_max
                peak_lat = seg["peak_lat"]
                peak_lon = seg["peak_lon"]

        return {
            "max_terrain_ft": max_ft,
            "peak_lat": peak_lat,
            "peak_lon": peak_lon,
        }


def load_terrain_grid(
    data_dir: Optional[str] = None,
    force_reload: bool = False,
    *,
    directory: Optional[str] = None,
    path: Optional[str] = None,
) -> Optional[TerrainGrid]:
    """
    Load the offline North America + Alaska (or CONUS fallback) max-elevation terrain grid
    using a thread-safe (abs_path, mtime_ns, size) cache.

    Resolution order when given a directory:
      1. <dir>/na_terrain_grid.bin.gz (North America + Alaska, 24..72N, -172..-52E)
      2. <dir>/us_terrain_grid.bin.gz (CONUS fallback, 24..50N, -125..-66E)
    If `path` is supplied or `data_dir`/`directory` points directly to a file, loads that file directly.
    Returns None gracefully when the file is absent or unreadable.
    """
    global _TERRAIN_CACHE_KEY, _TERRAIN_CACHE_GRID
    if path:
        resolved_path = os.path.abspath(path)
    else:
        base = directory if directory is not None else (data_dir if data_dir is not None else DATA_DIR)
        if os.path.isfile(base):
            resolved_path = os.path.abspath(base)
        else:
            resolved_path = os.path.abspath(get_terrain_grid_path(base, prefer_na=True))

    try:
        st = os.stat(resolved_path)
    except OSError:
        return None

    cache_key = (resolved_path, int(st.st_mtime_ns), int(st.st_size))
    if not force_reload:
        with _TERRAIN_CACHE_LOCK:
            if _TERRAIN_CACHE_KEY == cache_key and _TERRAIN_CACHE_GRID is not None:
                return _TERRAIN_CACHE_GRID

    try:
        with gzip.open(resolved_path, "rb") as fh:
            raw = fh.read()
        if len(raw) < TERRAIN_HEADER_STRUCT.size:
            logger.warning("Terrain grid file %s is truncated (header).", resolved_path)
            return None
        magic, rows, cols, _r1, _r2, min_lat, max_lat, min_lon, max_lon = (
            TERRAIN_HEADER_STRUCT.unpack_from(raw, 0)
        )
        if magic != TERRAIN_MAGIC:
            logger.warning("Terrain grid file %s has invalid magic %r.", resolved_path, magic)
            return None
        expected_body_bytes = int(rows) * int(cols) * 2
        body = raw[TERRAIN_HEADER_STRUCT.size :]
        if len(body) != expected_body_bytes:
            logger.warning(
                "Terrain grid file %s body length mismatch: got %d, expected %d.",
                resolved_path,
                len(body),
                expected_body_bytes,
            )
            return None
        data = array.array("H")
        data.frombytes(body)
        if sys.byteorder != "little":
            data.byteswap()
        grid = TerrainGrid(
            rows=rows,
            cols=cols,
            min_lat=min_lat,
            max_lat=max_lat,
            min_lon=min_lon,
            max_lon=max_lon,
            data=data,
            source_path=resolved_path,
            mtime_ns=int(st.st_mtime_ns),
            size_bytes=int(st.st_size),
        )
    except Exception as exc:
        logger.warning("Failed to load terrain grid from %s: %s", resolved_path, exc)
        return None

    with _TERRAIN_CACHE_LOCK:
        _TERRAIN_CACHE_KEY = cache_key
        _TERRAIN_CACHE_GRID = grid
        return _TERRAIN_CACHE_GRID


def save_terrain_grid(grid: TerrainGrid, dest_path: str) -> int:
    """Serialize a TerrainGrid into gzipped AFDEM001 binary format atomically; returns gz byte size."""
    header = TERRAIN_HEADER_STRUCT.pack(
        TERRAIN_MAGIC,
        grid.rows,
        grid.cols,
        0,
        0,
        grid.min_lat,
        grid.max_lat,
        grid.min_lon,
        grid.max_lon,
    )
    out_arr = grid.data
    if sys.byteorder != "little":
        out_arr = array.array("H", grid.data)
        out_arr.byteswap()
    gz_bytes = gzip.compress(header + out_arr.tobytes(), compresslevel=9)
    _atomic_write_bytes(dest_path, gz_bytes)
    clear_terrain_cache()
    return len(gz_bytes)


def _atomic_write_bytes(dest_path: str, payload: bytes) -> None:
    parent = os.path.dirname(os.path.abspath(dest_path))
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".terrain_", suffix=".tmp", dir=parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
        os.replace(tmp_path, dest_path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _build_terrain_grid(
    dest_path: str,
    *,
    rows: int,
    cols: int,
    min_lat: float,
    max_lat: float,
    min_lon: float,
    max_lon: float,
    x_range: Sequence[int],
    y_range: Sequence[int],
    force: bool = False,
    timeout: int = 20,
    max_workers: int = 8,
) -> Dict[str, Any]:
    """
    Shared Zoom-6 AWS Open Data Terrarium PNG tile fetcher & 2-arcmin AFDEM001 grid builder.
    """
    if not force and os.path.isfile(dest_path):
        existing = load_terrain_grid(path=dest_path, force_reload=False)
        if existing is not None:
            return {
                "updated": False,
                "reason": "already_exists",
                "path": dest_path,
                "rows": existing.rows,
                "cols": existing.cols,
                "size_bytes": os.path.getsize(dest_path),
            }

    grid_data = array.array("H", [0]) * (rows * cols)
    inv_lat_step = rows / (max_lat - min_lat)
    inv_lon_step = cols / (max_lon - min_lon)
    n_tiles_z = float(1 << TERRARIUM_ZOOM)
    headers = {"User-Agent": TERRAIN_USER_AGENT}

    tile_coords = [(tx, ty) for tx in x_range for ty in y_range]

    def _fetch_and_decode(coord: Tuple[int, int]) -> Tuple[int, int, int, int, bytes]:
        tx, ty = coord
        url = TERRARIUM_URL_TEMPLATE.format(x=tx, y=ty)
        validated_url = validate_allowed_https_url(url, ALLOWED_TERRAIN_HOSTS)
        req = urllib.request.Request(validated_url, headers=headers)
        with _urlopen_with_ssl_fallback(
            req, timeout=timeout, allowed_hosts=ALLOWED_TERRAIN_HOSTS
        ) as resp:
            raw_png = _read_response_bounded(resp, MAX_TILE_BYTES)
        width, height, rgb = _decode_png_rgb(raw_png)
        return (tx, ty, width, height, rgb)

    tiles_fetched = 0
    workers = max(1, min(int(max_workers), len(tile_coords))) if tile_coords else 1

    def _accumulate_tile(tx: int, ty: int, width: int, height: int, rgb: bytes) -> None:
        total_px_x = n_tiles_z * width
        total_px_y = n_tiles_z * height

        col_map: List[int] = []
        for px in range(width):
            lon = ((tx * width + px + 0.5) / total_px_x) * 360.0 - 180.0
            if min_lon <= lon <= max_lon:
                c = int((lon - min_lon) * inv_lon_step)
                if c >= cols:
                    c = cols - 1
                col_map.append(c)
            else:
                col_map.append(-1)

        row_map: List[int] = []
        for py in range(height):
            y_norm = (ty * height + py + 0.5) / total_px_y
            lat = math.degrees(math.atan(math.sinh(math.pi * (1.0 - 2.0 * y_norm))))
            if min_lat <= lat <= max_lat:
                r = int((lat - min_lat) * inv_lat_step)
                if r >= rows:
                    r = rows - 1
                row_map.append(r)
            else:
                row_map.append(-1)

        for py in range(height):
            r_idx = row_map[py]
            if r_idx < 0:
                continue
            row_grid_base = r_idx * cols
            rgb_row_base = py * width * 3
            for px in range(width):
                c_idx = col_map[px]
                if c_idx < 0:
                    continue
                off = rgb_row_base + px * 3
                meters = (rgb[off] * 256.0 + rgb[off + 1] + rgb[off + 2] / 256.0) - 32768.0
                if meters <= 0.0:
                    continue
                ft = int(round(meters * _METERS_TO_FEET))
                if ft > 30000:
                    ft = 30000
                g_idx = row_grid_base + c_idx
                if ft > grid_data[g_idx]:
                    grid_data[g_idx] = ft

    if workers > 1:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for tx, ty, width, height, rgb in pool.map(_fetch_and_decode, tile_coords):
                _accumulate_tile(tx, ty, width, height, rgb)
                tiles_fetched += 1
    else:
        for coord in tile_coords:
            tx, ty, width, height, rgb = _fetch_and_decode(coord)
            _accumulate_tile(tx, ty, width, height, rgb)
            tiles_fetched += 1

    header = TERRAIN_HEADER_STRUCT.pack(
        TERRAIN_MAGIC,
        rows,
        cols,
        0,
        0,
        min_lat,
        max_lat,
        min_lon,
        max_lon,
    )
    out_arr = grid_data
    if sys.byteorder != "little":
        out_arr = array.array("H", grid_data)
        out_arr.byteswap()

    gz_bytes = gzip.compress(header + out_arr.tobytes(), compresslevel=9)
    _atomic_write_bytes(dest_path, gz_bytes)
    clear_terrain_cache()

    return {
        "updated": True,
        "path": dest_path,
        "rows": rows,
        "cols": cols,
        "tiles_fetched": tiles_fetched,
        "max_elevation_ft": int(max(grid_data)) if grid_data else 0,
        "size_bytes": len(gz_bytes),
    }


def build_us_terrain_grid(
    data_dir: str = DATA_DIR,
    force: bool = False,
    *,
    output_path: Optional[str] = None,
    timeout: int = 20,
) -> Dict[str, Any]:
    """
    Fetch the 84 CONUS Zoom-6 AWS Open Data Terrarium PNG tiles (x=9..20, y=21..27),
    decode them in pure Python stdlib, compute the max-elevation 2-arcminute (780 x 1770)
    uint16 feet-MSL grid, and write atomically to <data_dir>/us_terrain_grid.bin.gz.
    """
    dest_path = output_path or get_terrain_grid_path(data_dir, prefer_na=False)
    return _build_terrain_grid(
        dest_path,
        rows=GRID_ROWS,
        cols=GRID_COLS,
        min_lat=GRID_MIN_LAT,
        max_lat=GRID_MAX_LAT,
        min_lon=GRID_MIN_LON,
        max_lon=GRID_MAX_LON,
        x_range=CONUS_Z6_X_RANGE,
        y_range=CONUS_Z6_Y_RANGE,
        force=force,
        timeout=timeout,
    )


def build_na_terrain_grid(
    output_path: Optional[str] = None,
    *,
    data_dir: str = DATA_DIR,
    force: bool = False,
    timeout: int = 20,
) -> Dict[str, Any]:
    """
    Fetch the 330 North America + Alaska Zoom-6 AWS Open Data Terrarium PNG tiles
    (x=1..22, y=13..27), decode them in pure Python stdlib, compute the max-elevation
    2-arcminute (1440 x 3600) uint16 feet-MSL grid covering 24..72N, -172..-52E,
    and write atomically to <data_dir>/na_terrain_grid.bin.gz (or `output_path`).
    """
    dest_path = output_path or get_na_terrain_grid_path(data_dir)
    return _build_terrain_grid(
        dest_path,
        rows=NA_GRID_ROWS,
        cols=NA_GRID_COLS,
        min_lat=NA_GRID_MIN_LAT,
        max_lat=NA_GRID_MAX_LAT,
        min_lon=NA_GRID_MIN_LON,
        max_lon=NA_GRID_MAX_LON,
        x_range=NA_Z6_X_RANGE,
        y_range=NA_Z6_Y_RANGE,
        force=force,
        timeout=timeout,
    )


# ---------------------------------------------------------------------------
# Combined Terrain + SUA Pass Pathfinder
# ---------------------------------------------------------------------------

def _point_near_ring_xy(
    x: float,
    y: float,
    ring_xy: Sequence[Tuple[float, float]],
    bb_xy: Tuple[float, float, float, float],
    buffer_nm: float,
) -> bool:
    """Return True if point (x, y) is inside ring_xy or within buffer_nm of any edge."""
    if (
        x < bb_xy[0] - buffer_nm
        or x > bb_xy[2] + buffer_nm
        or y < bb_xy[1] - buffer_nm
        or y > bb_xy[3] + buffer_nm
    ):
        return False
    if _point_in_ring_xy(x, y, ring_xy):
        return True
    if buffer_nm > 0.0:
        buf_sq = buffer_nm * buffer_nm
        n = len(ring_xy)
        for i in range(n):
            x1, y1 = ring_xy[i]
            x2, y2 = ring_xy[(i + 1) % n]
            if _point_line_dist_sq(x, y, x1, y1, x2, y2) <= buf_sq:
                return True
    return False


def _format_avoid_reason(
    max_allowed_terrain_ft: Optional[int],
    avoided_names: Sequence[str],
    *,
    terrain_avoided: bool,
) -> str:
    if terrain_avoided and avoided_names:
        if len(avoided_names) <= 2:
            return f"Avoid terrain & {', '.join(avoided_names)}"
        return f"Avoid terrain & {', '.join(avoided_names[:2])} +{len(avoided_names) - 2}"
    if terrain_avoided:
        if max_allowed_terrain_ft is not None:
            return f"Avoid terrain (>{int(max_allowed_terrain_ft):,}')"
        return "Avoid terrain"
    if avoided_names:
        if len(avoided_names) <= 3:
            return f"Avoid {', '.join(avoided_names)}"
        return f"Avoid {', '.join(avoided_names[:2])} +{len(avoided_names) - 2}"
    return "Avoid obstacle"


def route_leg_around_terrain_and_suas(
    lat1: float,
    lon1: float,
    lat2: float,
    lon2: float,
    terrain_grid: Optional[TerrainGrid] = None,
    max_allowed_terrain_ft: Optional[int] = None,
    suas: Optional[Sequence[Dict[str, Any]]] = None,
    buffer_nm: float = 2.0,
    endpoint_exempt_nm: float = 8.0,
    terrain_buffer_ft: int = 1000,
    allow_lowest_pass_fallback: bool = True,
) -> Dict[str, Any]:
    """
    Route a single leg (lat1, lon1)->(lat2, lon2) around high terrain and/or FAA SUAs.

    Returns:
      {
        "rerouted": bool,
        "terrain_rerouted": bool,
        "airspace_rerouted": bool,
        "terrain_impassable": bool,
        "min_required_alt_ft": Optional[int],
        "max_terrain_ft": Optional[int],
        "direct_max_terrain_ft": Optional[int],
        "path_coords": [[lat, lon], ...],
        "dogleg_waypoints": [{"lat": ..., "lon": ..., "label": "WP1", "reason": "..."}, ...],
        "distance_nm": float,
        "detour_nm": float,
        "terrain_detour_nm": float,
        "airspace_detour_nm": float,
        "avoided_names": [str, ...],
      }
    """
    direct_nm = _haversine_nm(lat1, lon1, lat2, lon2)
    direct_path = [[round(lat1, 5), round(lon1, 5)], [round(lat2, 5), round(lon2, 5)]]

    direct_terrain = (
        terrain_grid.sample_leg_terrain(lat1, lon1, lat2, lon2, step_nm=2.0)
        if terrain_grid is not None
        else {"max_terrain_ft": None, "peak_lat": None, "peak_lon": None}
    )
    direct_max_terrain_ft: Optional[int] = direct_terrain["max_terrain_ft"]

    active_suas: Sequence[Dict[str, Any]] = suas or ()
    blocking_suas: List[Dict[str, Any]] = (
        find_intersecting_suas(lat1, lon1, lat2, lon2, active_suas)
        if (active_suas and direct_nm >= 0.5)
        else []
    )

    eff_max_terrain: Optional[int] = (
        int(max_allowed_terrain_ft) if max_allowed_terrain_ft is not None else None
    )
    eff_exempt_nm = max(0.0, float(endpoint_exempt_nm))
    eff_terrain_buf_ft = max(0, int(terrain_buffer_ft))

    # Endpoint climb/descent allowance so high-elevation valley airports aren't falsely blocked
    start_elev_ft = terrain_grid.sample_point_ft(lat1, lon1) if terrain_grid is not None else None
    end_elev_ft = terrain_grid.sample_point_ft(lat2, lon2) if terrain_grid is not None else None
    if eff_max_terrain is not None:
        start_cap_ft = max(eff_max_terrain, (start_elev_ft or 0) + 1500)
        end_cap_ft = max(eff_max_terrain, (end_elev_ft or 0) + 1500)
    else:
        start_cap_ft = 65535
        end_cap_ft = 65535

    ref_lat = 0.5 * (lat1 + lat2)
    ref_lon = 0.5 * (lon1 + lon2)
    cos_ref = max(0.15, math.cos(math.radians(ref_lat)))

    def _to_xy(la: float, lo: float) -> Tuple[float, float]:
        return ((lo - ref_lon) * 60.0 * cos_ref, (la - ref_lat) * 60.0)

    start_xy = _to_xy(lat1, lon1)
    end_xy = _to_xy(lat2, lon2)
    exempt_sq = eff_exempt_nm * eff_exempt_nm

    def _point_terrain_clear(la: float, lo: float) -> bool:
        if terrain_grid is None or eff_max_terrain is None:
            return True
        elev = terrain_grid.sample_point_ft(la, lo)
        if elev is None:
            return True
        if elev <= eff_max_terrain:
            return True
        px, py = _to_xy(la, lo)
        dx1 = px - start_xy[0]
        dy1 = py - start_xy[1]
        if dx1 * dx1 + dy1 * dy1 <= exempt_sq:
            return elev <= start_cap_ft
        dx2 = px - end_xy[0]
        dy2 = py - end_xy[1]
        if dx2 * dx2 + dy2 * dy2 <= exempt_sq:
            return elev <= end_cap_ft
        return False

    def _segment_terrain_clear(
        a_lat: float,
        a_lon: float,
        b_lat: float,
        b_lon: float,
        step_nm: float = 1.5,
    ) -> bool:
        if terrain_grid is None or eff_max_terrain is None:
            return True
        seg_nm = _haversine_nm(a_lat, a_lon, b_lat, b_lon)
        steps = max(2, int(math.ceil(seg_nm / max(0.5, step_nm))))
        dlat = b_lat - a_lat
        dlon = b_lon - a_lon
        inv_steps = 1.0 / steps
        for i in range(steps + 1):
            t = i * inv_steps
            if not _point_terrain_clear(a_lat + dlat * t, a_lon + dlon * t):
                return False
        return True

    # Check if any interior sample (> endpoint_exempt_nm from endpoints) exceeds max_allowed_terrain_ft
    direct_terrain_blocked = False
    if terrain_grid is not None and eff_max_terrain is not None and direct_nm >= 0.5:
        interior_max = terrain_grid.sample_leg_interior_max_ft(
            lat1, lon1, lat2, lon2, endpoint_exempt_nm=eff_exempt_nm, step_nm=2.0
        )
        if interior_max is not None and interior_max > eff_max_terrain:
            direct_terrain_blocked = True

    # Case 1: Neither terrain nor SUA blocks -> clean direct result
    if not direct_terrain_blocked and not blocking_suas:
        return {
            "rerouted": False,
            "terrain_rerouted": False,
            "airspace_rerouted": False,
            "terrain_impassable": False,
            "min_required_alt_ft": None,
            "max_terrain_ft": direct_max_terrain_ft,
            "direct_max_terrain_ft": direct_max_terrain_ft,
            "path_coords": direct_path,
            "dogleg_waypoints": [],
            "distance_nm": round(direct_nm, 2),
            "detour_nm": 0.0,
            "terrain_detour_nm": 0.0,
            "airspace_detour_nm": 0.0,
            "avoided_names": [],
            "avoided_airspaces": [],
        }

    # Case 2: Only SUA blocks (direct leg terrain clear) -> try crisp SUA dogleg first
    if not direct_terrain_blocked and blocking_suas:
        sua_res = route_leg_around_suas(lat1, lon1, lat2, lon2, active_suas, buffer_nm=buffer_nm)
        sua_path = sua_res["path_coords"]
        sua_terrain_ok = True
        if terrain_grid is not None and eff_max_terrain is not None:
            for i in range(len(sua_path) - 1):
                if not _segment_terrain_clear(
                    sua_path[i][0], sua_path[i][1], sua_path[i + 1][0], sua_path[i + 1][1], step_nm=1.5
                ):
                    sua_terrain_ok = False
                    break
        if sua_terrain_ok:
            sua_terr = (
                terrain_grid.sample_path_terrain(sua_path, step_nm=2.0)
                if terrain_grid is not None
                else {"max_terrain_ft": None}
            )
            is_rr = bool(sua_res["rerouted"])
            det = float(sua_res["detour_nm"]) if is_rr else 0.0
            return {
                "rerouted": is_rr,
                "terrain_rerouted": False,
                "airspace_rerouted": is_rr,
                "terrain_impassable": False,
                "min_required_alt_ft": None,
                "max_terrain_ft": sua_terr["max_terrain_ft"],
                "direct_max_terrain_ft": direct_max_terrain_ft,
                "path_coords": sua_path,
                "dogleg_waypoints": list(sua_res["dogleg_waypoints"]),
                "distance_nm": sua_res["distance_nm"],
                "detour_nm": round(det, 2),
                "terrain_detour_nm": 0.0,
                "airspace_detour_nm": round(det, 2),
                "avoided_names": list(sua_res["avoided_names"]),
                "avoided_airspaces": list(sua_res.get("avoided_airspaces") or ()),
            }

    # Case 3: Terrain blocks (alone or together with SUA) -> bounded corridor A* pathfinder
    assert terrain_grid is not None and eff_max_terrain is not None

    margin_nm = max(120.0, min(180.0, direct_nm * 0.75))
    margin_lat = margin_nm / 60.0
    margin_lon = margin_lat / cos_ref

    b_min_lat = min(lat1, lat2) - margin_lat
    b_max_lat = max(lat1, lat2) + margin_lat
    b_min_lon = min(lon1, lon2) - margin_lon
    b_max_lon = max(lon1, lon2) + margin_lon

    for s in blocking_suas:
        bb = _get_sua_bbox(s)
        if bb is not None:
            b_min_lat = min(b_min_lat, bb[0] - 0.35)
            b_max_lat = max(b_max_lat, bb[2] + 0.35)
            b_min_lon = min(b_min_lon, bb[1] - 0.35 / cos_ref)
            b_max_lon = max(b_max_lon, bb[3] + 0.35 / cos_ref)

    # Keep A* search inside terrain_grid bounds (unless an endpoint itself lies outside)
    # so walled-in mountain barriers cannot be bypassed by stepping off the DEM edge.
    grid_lo_lat = min(terrain_grid.min_lat, lat1, lat2)
    grid_hi_lat = max(terrain_grid.max_lat, lat1, lat2)
    grid_lo_lon = min(terrain_grid.min_lon, lon1, lon2)
    grid_hi_lon = max(terrain_grid.max_lon, lon1, lon2)

    b_min_lat = max(-85.0, max(b_min_lat, grid_lo_lat))
    b_max_lat = min(85.0, min(b_max_lat, grid_hi_lat))
    b_min_lon = max(-180.0, max(b_min_lon, grid_lo_lon))
    b_max_lon = min(180.0, min(b_max_lon, grid_hi_lon))

    span_lat = max(0.05, b_max_lat - b_min_lat)
    span_lon = max(0.05, b_max_lon - b_min_lon)

    # Coarse ~4-arcmin (~4 NM) grid capped at 160x180 cells so narrow valleys stay open on long legs
    target_dlat = 4.0 / 60.0
    target_dlon = target_dlat / cos_ref
    n_rows = max(8, min(160, int(math.ceil(span_lat / target_dlat))))
    n_cols = max(8, min(180, int(math.ceil(span_lon / target_dlon))))
    cell_dlat = span_lat / n_rows
    cell_dlon = span_lon / n_cols
    cell_y_nm = cell_dlat * 60.0
    cell_x_nm = cell_dlon * 60.0 * cos_ref
    diag_nm = math.hypot(cell_x_nm, cell_y_nm)

    # Collect eligible SUAs overlapping the A* search bbox
    sua_buf_deg = max(0.05, (buffer_nm + 4.0) / 60.0)
    corridor_eligible_suas: List[Dict[str, Any]] = []
    corridor_sua_rings_xy: List[
        Tuple[Dict[str, Any], List[Tuple[float, float]], Tuple[float, float, float, float]]
    ] = []
    for s in active_suas:
        bb = _get_sua_bbox(s)
        if bb is not None:
            if (
                bb[2] < b_min_lat - sua_buf_deg
                or bb[0] > b_max_lat + sua_buf_deg
                or bb[3] < b_min_lon - sua_buf_deg / cos_ref
                or bb[1] > b_max_lon + sua_buf_deg / cos_ref
            ):
                continue
        if _point_in_sua(lat1, lon1, s) or _point_in_sua(lat2, lon2, s):
            continue
        corridor_eligible_suas.append(s)
        for ring in s.get("rings") or ():
            pts_xy = [_to_xy(float(p[0]), float(p[1])) for p in ring if len(p) >= 2]
            if len(pts_xy) >= 2 and math.hypot(pts_xy[0][0] - pts_xy[-1][0], pts_xy[0][1] - pts_xy[-1][1]) < 0.01:
                pts_xy.pop()
            if len(pts_xy) < 3:
                continue
            xs = [p[0] for p in pts_xy]
            ys = [p[1] for p in pts_xy]
            corridor_sua_rings_xy.append((s, pts_xy, (min(xs), min(ys), max(xs), max(ys))))

    def _cell_center_ll(r: int, c: int) -> Tuple[float, float]:
        return (b_min_lat + (r + 0.5) * cell_dlat, b_min_lon + (c + 0.5) * cell_dlon)

    def _ll_to_cell(la: float, lo: float) -> Tuple[int, int]:
        r = int((la - b_min_lat) / cell_dlat)
        c = int((lo - b_min_lon) / cell_dlon)
        r = max(0, min(n_rows - 1, r))
        c = max(0, min(n_cols - 1, c))
        return (r, c)

    s_cell = _ll_to_cell(lat1, lon1)
    e_cell = _ll_to_cell(lat2, lon2)

    # Lazy reusable per-cell metadata cache: (elev_ft: int, sua_blocked: bool, endpoint_zone: int)
    # endpoint_zone: 0 = enroute, 1 = start exempt radius, 2 = end exempt radius
    cell_meta_cache: Dict[Tuple[int, int], Tuple[int, bool, int]] = {}
    eff_buf_nm = max(0.0, float(buffer_nm))

    def _get_cell_meta(r: int, c: int) -> Tuple[int, bool, int]:
        key = (r, c)
        cached = cell_meta_cache.get(key)
        if cached is not None:
            return cached

        la_c = b_min_lat + (r + 0.5) * cell_dlat
        lo_c = b_min_lon + (c + 0.5) * cell_dlon
        # Each 2-arcmin DEM cell already stores max peak inside its 2 NM tile; sampling
        # the center point keeps 2-4 NM mountain valleys open on long 500+ NM legs.
        elev = terrain_grid.sample_point_ft(la_c, lo_c)
        elev_int = int(elev) if elev is not None else 0

        if key == s_cell or key == e_cell:
            meta = (elev_int, False, 0)
            cell_meta_cache[key] = meta
            return meta

        px, py = _to_xy(la_c, lo_c)
        dx1 = px - start_xy[0]
        dy1 = py - start_xy[1]
        dx2 = px - end_xy[0]
        dy2 = py - end_xy[1]
        if dx1 * dx1 + dy1 * dy1 <= exempt_sq:
            ep_zone = 1
        elif dx2 * dx2 + dy2 * dy2 <= exempt_sq:
            ep_zone = 2
        else:
            ep_zone = 0

        sua_blk = False
        for _s, ring_xy, bb_xy in corridor_sua_rings_xy:
            if _point_near_ring_xy(px, py, ring_xy, bb_xy, eff_buf_nm):
                sua_blk = True
                break

        meta = (elev_int, sua_blk, ep_zone)
        cell_meta_cache[key] = meta
        return meta

    neighbors = (
        (1, 0, cell_y_nm),
        (-1, 0, cell_y_nm),
        (0, 1, cell_x_nm),
        (0, -1, cell_x_nm),
        (1, 1, diag_nm),
        (1, -1, diag_nm),
        (-1, 1, diag_nm),
        (-1, -1, diag_nm),
    )

    def _run_astar_for_limit(limit_ft: int, max_exp: int = 24000) -> Optional[List[Tuple[int, int]]]:
        s_cap = max(limit_ft, start_cap_ft)
        e_cap = max(limit_ft, end_cap_ft)

        def _is_blocked(r: int, c: int) -> Tuple[bool, int]:
            elev_int, sua_blk, ep_zone = _get_cell_meta(r, c)
            if (r, c) == s_cell or (r, c) == e_cell:
                return (False, elev_int)
            if sua_blk:
                return (True, elev_int)
            if elev_int > limit_ft:
                if ep_zone == 1:
                    if elev_int > s_cap:
                        return (True, elev_int)
                elif ep_zone == 2:
                    if elev_int > e_cap:
                        return (True, elev_int)
                else:
                    return (True, elev_int)
            return (False, elev_int)

        denom_elev = max(1000.0, float(limit_ft))
        g_score: Dict[Tuple[int, int], float] = {s_cell: 0.0}
        came_from: Dict[Tuple[int, int], Tuple[int, int]] = {}
        closed: Set[Tuple[int, int]] = set()
        h0 = math.hypot((e_cell[1] - s_cell[1]) * cell_x_nm, (e_cell[0] - s_cell[0]) * cell_y_nm)
        open_heap: List[Tuple[float, float, Tuple[int, int]]] = [(h0, 0.0, s_cell)]
        expansions = 0

        while open_heap and expansions < max_exp:
            _f, g_cur, cur = heapq.heappop(open_heap)
            if cur in closed:
                continue
            closed.add(cur)
            expansions += 1
            if cur == e_cell:
                raw_cells_out: List[Tuple[int, int]] = []
                node = e_cell
                while node != s_cell:
                    raw_cells_out.append(node)
                    node = came_from[node]
                raw_cells_out.append(s_cell)
                raw_cells_out.reverse()
                return raw_cells_out

            cr, cc = cur
            c_lat, c_lon = _cell_center_ll(cr, cc)
            for dr, dc, step_nm in neighbors:
                nr = cr + dr
                nc = cc + dc
                if not (0 <= nr < n_rows and 0 <= nc < n_cols):
                    continue
                nxt = (nr, nc)
                if nxt in closed:
                    continue
                blk, elev_ft = _is_blocked(nr, nc)
                if blk:
                    continue
                # Prevent stepping across a narrow ridge that lies between two cell centers
                if step_nm > 3.2 and nxt != e_cell and cur != s_cell:
                    n_lat, n_lon = _cell_center_ll(nr, nc)
                    mid_elev = terrain_grid.sample_point_ft(0.5 * (c_lat + n_lat), 0.5 * (c_lon + n_lon))
                    if mid_elev is not None and int(mid_elev) > limit_ft:
                        # Respect endpoint climb/descent cap near start/end
                        m_px, m_py = _to_xy(0.5 * (c_lat + n_lat), 0.5 * (c_lon + n_lon))
                        if (m_px - start_xy[0]) ** 2 + (m_py - start_xy[1]) ** 2 <= exempt_sq:
                            if int(mid_elev) > s_cap:
                                continue
                        elif (m_px - end_xy[0]) ** 2 + (m_py - end_xy[1]) ** 2 <= exempt_sq:
                            if int(mid_elev) > e_cap:
                                continue
                        else:
                            continue
                # Prevent diagonal corner-cutting past any blocked orthogonal cell
                if dr != 0 and dc != 0:
                    if _is_blocked(cr + dr, cc)[0] or _is_blocked(cr, cc + dc)[0]:
                        continue
                ratio = elev_ft / denom_elev
                if ratio < 0.0:
                    ratio = 0.0
                elif ratio > 1.0:
                    ratio = 1.0
                soft_mult = 1.0 + 0.12 * (ratio * ratio * ratio)
                cand_g = g_cur + step_nm * soft_mult
                if cand_g >= g_score.get(nxt, float("inf")):
                    continue
                g_score[nxt] = cand_g
                came_from[nxt] = cur
                h_nxt = math.hypot((e_cell[1] - nc) * cell_x_nm, (e_cell[0] - nr) * cell_y_nm)
                heapq.heappush(open_heap, (cand_g + h_nxt, cand_g, nxt))
        return None

    # Helper for impassable fallback (direct line or SUA-only detour when no lower pass exists)
    def _impassable_fallback() -> Dict[str, Any]:
        if blocking_suas:
            sua_fb = route_leg_around_suas(lat1, lon1, lat2, lon2, active_suas, buffer_nm=buffer_nm)
            fb_path = sua_fb["path_coords"]
            fb_wps = list(sua_fb["dogleg_waypoints"])
            fb_dist = sua_fb["distance_nm"]
            fb_detour = float(sua_fb["detour_nm"]) if sua_fb["rerouted"] else 0.0
            fb_sua_rr = bool(sua_fb["rerouted"])
            fb_names = list(sua_fb["avoided_names"])
            fb_airspaces = list(sua_fb.get("avoided_airspaces") or ())
        else:
            fb_path = direct_path
            fb_wps = []
            fb_dist = round(direct_nm, 2)
            fb_detour = 0.0
            fb_sua_rr = False
            fb_names = []
            fb_airspaces = []

        fb_terr = terrain_grid.sample_path_terrain(fb_path, step_nm=2.0)
        peak_ft = fb_terr["max_terrain_ft"] if fb_terr["max_terrain_ft"] is not None else direct_max_terrain_ft
        base_peak = direct_max_terrain_ft if direct_max_terrain_ft is not None else (peak_ft or 0)
        min_req_alt = int(math.ceil((base_peak + eff_terrain_buf_ft) / 500.0) * 500)
        return {
            "rerouted": fb_sua_rr,
            "terrain_rerouted": False,
            "airspace_rerouted": fb_sua_rr,
            "terrain_impassable": True,
            "min_required_alt_ft": min_req_alt,
            "max_terrain_ft": peak_ft,
            "direct_max_terrain_ft": direct_max_terrain_ft,
            "path_coords": fb_path,
            "dogleg_waypoints": fb_wps,
            "distance_nm": fb_dist,
            "detour_nm": round(fb_detour, 2),
            "terrain_detour_nm": 0.0,
            "airspace_detour_nm": round(fb_detour, 2) if fb_sua_rr else 0.0,
            "avoided_names": fb_names,
            "avoided_airspaces": fb_airspaces,
        }

    # Try strict pass at requested eff_max_terrain first
    raw_cells = _run_astar_for_limit(eff_max_terrain)
    active_limit_ft = eff_max_terrain
    used_lowest_pass_fallback = False

    # If impassable at requested altitude, binary-search for the lowest feasible mountain pass
    # (only adopted if it meaningfully lowers peak terrain by >= 1,000 ft vs the direct line)
    if (
        allow_lowest_pass_fallback
        and raw_cells is None
        and direct_max_terrain_ft is not None
        and direct_max_terrain_ft > eff_max_terrain + 1000
    ):
        lo_step = (eff_max_terrain // 500) + 1
        hi_step = (direct_max_terrain_ft - 1000) // 500
        best_cells: Optional[List[Tuple[int, int]]] = None
        best_step_limit: Optional[int] = None
        if lo_step <= hi_step:
            # Quick check at upper bound first; skip binary search if even direct_max - 1000 is walled in
            probe_hi = _run_astar_for_limit(hi_step * 500, max_exp=10000)
            if probe_hi is not None:
                best_cells = probe_hi
                best_step_limit = hi_step * 500
                hi_s = hi_step - 1
                lo_s = lo_step
                while lo_s <= hi_s:
                    mid_s = (lo_s + hi_s) // 2
                    cand_cells = _run_astar_for_limit(mid_s * 500, max_exp=10000)
                    if cand_cells is not None:
                        best_cells = cand_cells
                        best_step_limit = mid_s * 500
                        hi_s = mid_s - 1
                    else:
                        lo_s = mid_s + 1
        if best_cells is not None and best_step_limit is not None:
            raw_cells = best_cells
            active_limit_ft = best_step_limit
            used_lowest_pass_fallback = True

    if raw_cells is None:
        return _impassable_fallback()

    raw_ll: List[Tuple[float, float]] = [(lat1, lon1)]
    for rc in raw_cells[1:-1]:
        raw_ll.append(_cell_center_ll(rc[0], rc[1]))
    raw_ll.append((lat2, lon2))

    # Combined segment clearance check (terrain at active_limit_ft AND SUA) for string-pull & simplification
    def _segment_terrain_clear_limit(
        a_lat: float, a_lon: float, b_lat: float, b_lon: float, step_nm: float = 1.5
    ) -> bool:
        if active_limit_ft == eff_max_terrain:
            return _segment_terrain_clear(a_lat, a_lon, b_lat, b_lon, step_nm=step_nm)
        seg_nm = _haversine_nm(a_lat, a_lon, b_lat, b_lon)
        steps = max(2, int(math.ceil(seg_nm / max(0.5, step_nm))))
        s_cap = max(active_limit_ft, start_cap_ft)
        e_cap = max(active_limit_ft, end_cap_ft)
        for i in range(steps + 1):
            t = i / steps
            la = a_lat + (b_lat - a_lat) * t
            lo = a_lon + (b_lon - a_lon) * t
            elev = terrain_grid.sample_point_ft(la, lo)
            if elev is None or elev <= active_limit_ft:
                continue
            px, py = _to_xy(la, lo)
            dx1 = px - start_xy[0]
            dy1 = py - start_xy[1]
            if dx1 * dx1 + dy1 * dy1 <= exempt_sq:
                if elev <= s_cap:
                    continue
                return False
            dx2 = px - end_xy[0]
            dy2 = py - end_xy[1]
            if dx2 * dx2 + dy2 * dy2 <= exempt_sq:
                if elev <= e_cap:
                    continue
                return False
            return False
        return True

    def _segment_sua_clear(a_lat: float, a_lon: float, b_lat: float, b_lon: float) -> bool:
        if not corridor_eligible_suas:
            return True
        s_min_la = min(a_lat, b_lat)
        s_max_la = max(a_lat, b_lat)
        s_min_lo = min(a_lon, b_lon)
        s_max_lo = max(a_lon, b_lon)
        for s in corridor_eligible_suas:
            bb = _get_sua_bbox(s)
            if bb is not None:
                if s_max_la < bb[0] or s_min_la > bb[2] or s_max_lo < bb[1] or s_min_lo > bb[3]:
                    continue
            for ring in s.get("rings") or ():
                if segment_intersects_ring(a_lat, a_lon, b_lat, b_lon, ring):
                    return False
        return True

    def _segment_clear_both(a_lat: float, a_lon: float, b_lat: float, b_lon: float) -> bool:
        if not _segment_sua_clear(a_lat, a_lon, b_lat, b_lon):
            return False
        return _segment_terrain_clear_limit(a_lat, a_lon, b_lat, b_lon, step_nm=1.5)

    # 1. Greedy string-pulling on raw A* path
    def _string_pull_ll(pts: List[Tuple[float, float]]) -> List[Tuple[float, float]]:
        if len(pts) <= 2:
            return list(pts)
        out = [pts[0]]
        i = 0
        n = len(pts)
        while i < n - 1:
            best_j = i + 1
            for j in range(n - 1, i + 1, -1):
                if _segment_clear_both(pts[i][0], pts[i][1], pts[j][0], pts[j][1]):
                    best_j = j
                    break
            out.append(pts[best_j])
            i = best_j
        return out

    pulled = _string_pull_ll(raw_ll)

    # 2. Douglas-Peucker simplification (2.0 NM tolerance in local NM plane) if all segments stay clear
    if len(pulled) > 3:
        pulled_xy = [_to_xy(la, lo) for la, lo in pulled]
        dp_xy = _dp_simplify_open(pulled_xy, tol=2.0)
        if len(dp_xy) < len(pulled_xy):
            xy_to_ll = {pulled_xy[i]: pulled[i] for i in range(len(pulled))}
            dp_ll = [xy_to_ll[p] for p in dp_xy if p in xy_to_ll]
            if len(dp_ll) >= 3 and dp_ll[0] == pulled[0] and dp_ll[-1] == pulled[-1]:
                if all(
                    _segment_clear_both(dp_ll[i][0], dp_ll[i][1], dp_ll[i + 1][0], dp_ll[i + 1][1])
                    for i in range(len(dp_ll) - 1)
                ):
                    pulled = dp_ll

    # 3. Cap turning waypoints cleanly to <= 6 without violating clearance
    while len(pulled) - 2 > 6:
        best_idx = -1
        best_dev = float("inf")
        for i in range(1, len(pulled) - 1):
            a_pt = pulled[i - 1]
            p_pt = pulled[i]
            b_pt = pulled[i + 1]
            if not _segment_clear_both(a_pt[0], a_pt[1], b_pt[0], b_pt[1]):
                continue
            ax, ay = _to_xy(a_pt[0], a_pt[1])
            px, py = _to_xy(p_pt[0], p_pt[1])
            bx, by = _to_xy(b_pt[0], b_pt[1])
            dev = _point_line_dist_sq(px, py, ax, ay, bx, by)
            if dev < best_dev:
                best_dev = dev
                best_idx = i
        if best_idx == -1:
            break
        pulled.pop(best_idx)

    # Final verification: ensure path actually avoids high terrain and has >= 1 turning waypoint
    path_coords = [[round(la, 5), round(lo, 5)] for la, lo in pulled]
    if len(path_coords) < 3:
        return _impassable_fallback()

    final_terr = terrain_grid.sample_path_terrain(path_coords, step_nm=2.0)
    final_max_ft = final_terr["max_terrain_ft"]
    if used_lowest_pass_fallback and direct_max_terrain_ft is not None and final_max_ft is not None:
        if final_max_ft >= direct_max_terrain_ft - 750:
            return _impassable_fallback()

    # Determine avoided SUA names & metadata (direct blocking SUAs + any corridor SUA skirted by a turn)
    avoided_names: List[str] = []
    avoided_airspaces: List[Dict[str, Any]] = []
    seen_names: Set[str] = set()
    for s in blocking_suas:
        nm = str(s.get("name") or "").strip()
        if nm and nm not in seen_names:
            seen_names.add(nm)
            avoided_names.append(nm)
            avoided_airspaces.append({
                "name": nm,
                "type_code": str(s.get("type_code") or "").strip().upper(),
                "country": str(s.get("country") or "US").strip().upper(),
                "altitude_label": str(s.get("altitude_label") or "").strip(),
            })

    if corridor_sua_rings_xy:
        skirt_nm = eff_buf_nm + 6.0
        for wp_la, wp_lo in pulled[1:-1]:
            wx, wy = _to_xy(wp_la, wp_lo)
            for s, ring_xy, bb_xy in corridor_sua_rings_xy:
                nm = str(s.get("name") or "").strip()
                if not nm or nm in seen_names:
                    continue
                if _point_near_ring_xy(wx, wy, ring_xy, bb_xy, skirt_nm):
                    seen_names.add(nm)
                    avoided_names.append(nm)
                    avoided_airspaces.append({
                        "name": nm,
                        "type_code": str(s.get("type_code") or "").strip().upper(),
                        "country": str(s.get("country") or "US").strip().upper(),
                        "altitude_label": str(s.get("altitude_label") or "").strip(),
                    })

    airspace_rerouted = bool(avoided_names)
    reason_str = _format_avoid_reason(
        active_limit_ft, avoided_names, terrain_avoided=True
    )

    dogleg_waypoints = [
        {
            "lat": round(pt[0], 5),
            "lon": round(pt[1], 5),
            "label": f"WP{idx}",
            "reason": reason_str,
        }
        for idx, pt in enumerate(pulled[1:-1], start=1)
    ]

    total_dist_nm = 0.0
    for i in range(len(path_coords) - 1):
        total_dist_nm += _haversine_nm(
            path_coords[i][0],
            path_coords[i][1],
            path_coords[i + 1][0],
            path_coords[i + 1][1],
        )
    detour_nm = max(0.0, total_dist_nm - direct_nm)

    min_req_out = (
        int(math.ceil(((final_max_ft or active_limit_ft) + eff_terrain_buf_ft) / 500.0) * 500)
        if used_lowest_pass_fallback
        else None
    )

    return {
        "rerouted": True,
        "terrain_rerouted": True,
        "airspace_rerouted": airspace_rerouted,
        "terrain_impassable": bool(used_lowest_pass_fallback),
        "min_required_alt_ft": min_req_out,
        "max_terrain_ft": final_max_ft,
        "direct_max_terrain_ft": direct_max_terrain_ft,
        "path_coords": path_coords,
        "dogleg_waypoints": dogleg_waypoints,
        "distance_nm": round(total_dist_nm, 2),
        "detour_nm": round(detour_nm, 2),
        "terrain_detour_nm": round(detour_nm, 2),
        "airspace_detour_nm": round(detour_nm, 2) if airspace_rerouted else 0.0,
        "avoided_names": avoided_names,
        "avoided_airspaces": avoided_airspaces,
    }


def _main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build or inspect the offline North America + Alaska / CONUS max-elevation terrain DEM grid."
    )
    parser.add_argument(
        "--build",
        action="store_true",
        help="Fetch Zoom-6 Terrarium tiles and write the terrain grid.",
    )
    parser.add_argument(
        "--region",
        choices=("na", "us"),
        default="na",
        help="Region to build: 'na' (North America + Alaska, default) or 'us' (CONUS).",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Optional explicit output path for the built .bin.gz terrain grid.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Rebuild even if the target terrain grid already exists.",
    )
    parser.add_argument(
        "--data-dir",
        default=DATA_DIR,
        help=f"Target data directory (default: {DATA_DIR}).",
    )
    args = parser.parse_args(argv)

    if args.build:
        if args.region == "us":
            meta = build_us_terrain_grid(
                data_dir=args.data_dir, force=args.force, output_path=args.output
            )
        else:
            meta = build_na_terrain_grid(
                output_path=args.output, data_dir=args.data_dir, force=args.force
            )
        print(
            f"Terrain grid ({args.region.upper()}) {'built' if meta.get('updated') else 'up-to-date'}: "
            f"{meta.get('path')} ({meta.get('rows')}x{meta.get('cols')}, "
            f"max={meta.get('max_elevation_ft', 0):,}' MSL, "
            f"{meta.get('size_bytes', 0):,} bytes)"
        )
        return 0

    grid = load_terrain_grid(data_dir=args.data_dir)
    if grid is None:
        print(
            f"No terrain grid found in {args.data_dir} "
            f"(checked {NA_TERRAIN_GRID_FILE} and {TERRAIN_FILENAME}). Run with --build."
        )
        return 1
    print(
        f"Loaded terrain grid ({grid._source_path}): {grid.rows}x{grid.cols} "
        f"[{grid.min_lat}..{grid.max_lat}N, {grid.min_lon}..{grid.max_lon}E]"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
