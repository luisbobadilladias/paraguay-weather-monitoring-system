"""GOES-19 GLM L2 lightning (LCFA) from the NOAA open-data bucket on AWS, over plain HTTPS.

Files: GLM-L2-LCFA/YYYY/DDD/HH/OR_GLM-L2-LCFA_G19_sYYYYDDDHHMMSSt_e..._c....nc, one per 20 s
(~430 KB each). Files are read in memory with h5py.

One `RegionCache` keeps the flashes over Paraguay (plus a margin) for the last `keep_minutes`,
as (epoch_s, lat, lon). Each refresh downloads only files it hasn't parsed yet, so a warm
instance fetches ~3 files a minute however many visitors there are; a cold start fetches the
whole window (~90 files). Per-point distances are computed from that list on demand.
"""

from __future__ import annotations

import io
import logging
import re
import threading
import time
from collections.abc import Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import h5py
import httpx
import numpy as np

from weatheralert.config import PY_LAT_MAX, PY_LAT_MIN, PY_LON_MAX, PY_LON_MIN, GlmConfig
from weatheralert.geo import bearing_deg, compass_es, haversine_km
from weatheralert.sources import http_get

log = logging.getLogger(__name__)

J2000 = datetime(2000, 1, 1, 12, tzinfo=UTC)
_KEY_START_RE = re.compile(r"_s(\d{4})(\d{3})(\d{2})(\d{2})(\d{2})(\d)_e")
_KEY_RE = re.compile(r"<Key>([^<]+)</Key>")

RegionFlash = tuple[float, float, float]  # (epoch seconds, lat, lon)
Flash = tuple[float, float, float]  # (epoch seconds, distance km, bearing deg) from a point


# --------------------------------------------------------------------------- bucket listing


def key_start_time(key: str) -> datetime:
    m = _KEY_START_RE.search(key)
    if not m:
        raise ValueError(f"unrecognised GLM key: {key}")
    year, doy, hh, mm, ss, tenth = (int(g) for g in m.groups())
    return datetime(year, 1, 1, hh, mm, ss, tenth * 100_000, tzinfo=UTC) + timedelta(days=doy - 1)


def hour_prefixes(product: str, start: datetime, end: datetime) -> list[str]:
    t = start.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    out = []
    while t <= end:
        out.append(f"{product}/{t:%Y}/{t.timetuple().tm_yday:03d}/{t:%H}/")
        t += timedelta(hours=1)
    return out


def list_keys(client: httpx.Client, g: GlmConfig, start: datetime, end: datetime) -> list[str]:
    """Keys whose start time is in [start, end). S3 ListObjectsV2 over HTTPS (public bucket)."""
    keys: list[str] = []
    for prefix in hour_prefixes(g.product, start, end):
        params = {"list-type": "2", "prefix": prefix}
        while True:
            body = http_get(client, g.bucket_url + "/", params=params).text
            keys += [k for k in _KEY_RE.findall(body) if start <= key_start_time(k) < end]
            token = re.search(r"<NextContinuationToken>([^<]+)</NextContinuationToken>", body)
            if not token:
                break
            params["continuation-token"] = token.group(1)
    return sorted(set(keys))


# --------------------------------------------------------------------------- parsing


def _attr(ds: h5py.Dataset, name: str) -> Any:
    value = ds.attrs.get(name)
    if isinstance(value, np.ndarray) and value.size == 1:
        value = value.item()
    return value.decode() if isinstance(value, bytes) else value


def read_cf(ds: h5py.Dataset) -> np.ndarray:
    """Decode a CF/netCDF variable: _Unsigned, _FillValue (-> NaN), scale_factor/add_offset."""
    arr = np.asarray(ds[()])
    fill = _attr(ds, "_FillValue")
    missing = (arr == fill) if fill is not None else np.zeros(arr.shape, dtype=bool)
    if _attr(ds, "_Unsigned") == "true" and arr.dtype.kind == "i":
        arr = arr.view(arr.dtype.str.replace("i", "u"))
    out = arr.astype(np.float64)
    scale, offset = _attr(ds, "scale_factor"), _attr(ds, "add_offset")
    if scale is not None:
        out = out * float(scale)
    if offset is not None:
        out = out + float(offset)
    out[missing] = np.nan
    return out


def region_bounds(pad_deg: float) -> tuple[float, float, float, float]:
    return PY_LAT_MIN - pad_deg, PY_LAT_MAX + pad_deg, PY_LON_MIN - pad_deg, PY_LON_MAX + pad_deg


def extract_region_flashes(
    data: bytes, bounds: tuple[float, float, float, float], good_quality_only: bool = False
) -> list[RegionFlash]:
    """Flashes inside the (lat_min, lat_max, lon_min, lon_max) box as (epoch_s, lat, lon)."""
    lat_min, lat_max, lon_min, lon_max = bounds
    with h5py.File(io.BytesIO(data), "r") as ds:
        lat = read_cf(ds["flash_lat"])
        lon = read_cf(ds["flash_lon"])
        offs = read_cf(ds["flash_time_offset_of_first_event"])
        product_time = float(read_cf(ds["product_time"]))
        quality = read_cf(ds["flash_quality_flag"]) if good_quality_only else np.zeros(lat.shape)
    if lat.size == 0:
        return []
    # NaN (fill) positions and times fail every comparison, so they drop out here too.
    keep = (
        (lat >= lat_min) & (lat <= lat_max) & (lon >= lon_min) & (lon <= lon_max)
        & (quality == 0) & np.isfinite(offs)
    )
    base = J2000.timestamp() + product_time
    return [
        (round(float(base + o), 2), round(float(a), 4), round(float(b), 4))
        for o, a, b in zip(offs[keep], lat[keep], lon[keep], strict=True)
    ]


# --------------------------------------------------------------------------- shared cache


@dataclass
class RegionSnapshot:
    data_time: datetime  # end of the newest file parsed
    flashes: list[RegionFlash]
    files_fetched: int  # by the refresh that produced this snapshot
    stale: bool


class RegionCache:
    """Flashes over Paraguay for the last `keep_minutes`, refreshed incrementally."""

    def __init__(self, g: GlmConfig) -> None:
        self.g = g
        self.bounds = region_bounds(g.pad_deg)
        self._lock = threading.Lock()
        self._by_key: dict[str, list[RegionFlash]] = {}
        self._snapshot: RegionSnapshot | None = None
        self._at = 0.0

    def get(self, client: httpx.Client, now: datetime) -> RegionSnapshot:
        with self._lock:
            if self._snapshot is None or time.monotonic() - self._at >= self.g.refresh_seconds:
                self._snapshot = self._refresh(client, now)
                self._at = time.monotonic()
            return self._snapshot

    def _refresh(self, client: httpx.Client, now: datetime) -> RegionSnapshot:
        g = self.g
        start = now - timedelta(minutes=g.keep_minutes)
        keys = list_keys(client, g, start, now + timedelta(minutes=1))
        new = [k for k in keys if k not in self._by_key]
        log.info("glm: %d listed, %d new", len(keys), len(new))

        def one(key: str) -> tuple[str, list[RegionFlash]]:
            body = http_get(client, f"{g.bucket_url}/{key}").content
            return key, extract_region_flashes(body, self.bounds, g.good_quality_only)

        if new:
            with ThreadPoolExecutor(max_workers=g.download_workers) as pool:
                for key, flashes in pool.map(one, new):
                    self._by_key[key] = flashes
        listed = set(keys)
        for key in [k for k in self._by_key if k not in listed]:
            del self._by_key[key]  # fell out of the window

        newest = keys[-1] if keys else None
        data_time = key_start_time(newest) + timedelta(seconds=20) if newest else start
        stale = (now - data_time) > timedelta(minutes=g.max_data_age_minutes)
        if stale and not keys:
            raise RuntimeError(f"sin archivos GLM en los últimos {g.keep_minutes} min")
        flashes = sorted(f for fl in self._by_key.values() for f in fl)
        return RegionSnapshot(data_time, flashes, len(new), stale)


# --------------------------------------------------------------------------- per point


def flashes_near(flashes: Sequence[RegionFlash], lat: float, lon: float, max_km: float) -> list[tuple[float, float, float, float, float]]:
    """(epoch_s, dist_km, bearing_deg, lat, lon) for flashes within max_km of the point."""
    if not flashes:
        return []
    arr = np.asarray(flashes, dtype=np.float64)
    t, flat, flon = arr[:, 0], arr[:, 1], arr[:, 2]
    pad = max_km / 111.0 + 0.2
    box = (np.abs(flat - lat) <= pad) & (np.abs(flon - lon) <= pad / max(np.cos(np.radians(lat)), 0.1))
    t, flat, flon = t[box], flat[box], flon[box]
    dist = haversine_km(lat, lon, flat, flon)
    near = dist <= max_km
    brg = bearing_deg(lat, lon, flat[near], flon[near])
    return [
        (float(a), round(float(d), 2), round(float(b), 1), float(la), float(lo))
        for a, d, b, la, lo in zip(t[near], dist[near], brg, flat[near], flon[near], strict=True)
    ]


@dataclass
class WindowStats:
    end: datetime
    minutes: int
    counts: dict[float, int]  # ring km -> flash count within ring
    nearest_km: float | None
    nearest_bearing: float | None

    def count(self, ring_km: float) -> int:
        if ring_km in self.counts:
            return self.counts[ring_km]
        raise KeyError(f"ring {ring_km} km not configured (have {sorted(self.counts)})")

    def describe(self) -> str:
        rings = ", ".join(f"≤{r:g} km: {c}" for r, c in sorted(self.counts.items()))
        near = (
            f"el más cercano a {self.nearest_km:.0f} km al {compass_es(self.nearest_bearing or 0)}"
            if self.nearest_km is not None
            else "sin rayos"
        )
        return f"{rings} · {near}"


def window_stats(
    flashes: Iterable[Flash], end: datetime, minutes: int, rings_km: Sequence[float]
) -> WindowStats:
    t1 = end.timestamp()
    t0 = t1 - minutes * 60
    counts = {float(r): 0 for r in rings_km}
    nearest: Flash | None = None
    for f in flashes:
        if not (t0 < f[0] <= t1):
            continue
        for r in counts:
            if f[1] <= r:
                counts[r] += 1
        if nearest is None or f[1] < nearest[1]:
            nearest = f
    return WindowStats(
        end=end,
        minutes=minutes,
        counts=counts,
        nearest_km=nearest[1] if nearest else None,
        nearest_bearing=nearest[2] if nearest else None,
    )
