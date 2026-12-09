"""GOES-19 GLM L2 lightning (LCFA) from the NOAA open-data bucket on AWS.

Files: s3://noaa-goes19/GLM-L2-LCFA/YYYY/DDD/HH/OR_GLM-L2-LCFA_G19_sYYYYDDDHHMMSSt_e..._c....nc
One file per 20 s. Files are read in memory with h5py (no temp files on disk). netCDF4 can
read from memory too, but its HDF5 layer prints hundreds of diagnostic lines per file.

Only flashes within the outermost ring are kept, as (epoch_s, dist_km, bearing_deg). The
runner persists that small list in state, so each run downloads only files it hasn't seen.
"""

from __future__ import annotations

import io
import logging
import re
from collections.abc import Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import boto3
import h5py
import numpy as np
from botocore import UNSIGNED
from botocore.config import Config as BotoConfig

from weatheralert.config import Config
from weatheralert.geo import bearing_deg, compass_es, haversine_km

log = logging.getLogger(__name__)

J2000 = datetime(2000, 1, 1, 12, tzinfo=UTC)
_KEY_START_RE = re.compile(r"_s(\d{4})(\d{3})(\d{2})(\d{2})(\d{2})(\d)_e")

Flash = tuple[float, float, float]  # (epoch seconds, distance km, bearing deg)


# --------------------------------------------------------------------------- S3 listing


def make_s3_client() -> Any:
    return boto3.client(
        "s3",
        region_name="us-east-1",
        config=BotoConfig(signature_version=UNSIGNED, retries={"max_attempts": 3}, max_pool_connections=32),
    )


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


def list_keys(
    s3: Any, bucket: str, product: str, start: datetime, end: datetime, after_key: str | None = None
) -> list[str]:
    """Keys whose start time is in [start, end), strictly after `after_key` if given."""
    keys: list[str] = []
    paginator = s3.get_paginator("list_objects_v2")
    for prefix in hour_prefixes(product, start, end):
        kwargs: dict[str, Any] = {"Bucket": bucket, "Prefix": prefix}
        if after_key:
            kwargs["StartAfter"] = after_key
        for page in paginator.paginate(**kwargs):
            for obj in page.get("Contents", []):
                key = obj["Key"]
                if start <= key_start_time(key) < end:
                    keys.append(key)
    return sorted(keys)


# --------------------------------------------------------------------------- parsing


def _attr(ds: h5py.Dataset, name: str) -> Any:
    value = ds.attrs.get(name)
    if isinstance(value, np.ndarray) and value.size == 1:
        value = value.item()
    return value.decode() if isinstance(value, bytes) else value


def read_cf(ds: h5py.Dataset) -> np.ndarray:
    """Decode a CF/netCDF variable: _Unsigned, _FillValue (-> NaN), scale_factor/add_offset."""
    raw = ds[()]
    arr = np.asarray(raw)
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


def extract_flashes(
    data: bytes, home_lat: float, home_lon: float, max_km: float, good_quality_only: bool = False
) -> list[Flash]:
    with h5py.File(io.BytesIO(data), "r") as ds:
        lat = read_cf(ds["flash_lat"])
        lon = read_cf(ds["flash_lon"])
        offs = read_cf(ds["flash_time_offset_of_first_event"])
        product_time = float(read_cf(ds["product_time"]))
        quality = read_cf(ds["flash_quality_flag"]) if good_quality_only else np.zeros(lat.shape)
    if lat.size == 0:
        return []
    # Cheap bounding box first (1° lat ≈ 111 km), then exact haversine. NaN (fill) positions
    # and times fail every comparison, so they drop out here too.
    pad = max_km / 111.0 + 0.5
    box = (
        (np.abs(lat - home_lat) <= pad)
        & (np.abs(lon - home_lon) <= pad / max(np.cos(np.radians(home_lat)), 0.1))
        & (quality == 0)
        & np.isfinite(offs)
    )
    if not box.any():
        return []
    lat, lon, offs = lat[box], lon[box], offs[box]
    dist = haversine_km(home_lat, home_lon, lat, lon)
    near = dist <= max_km
    base = J2000.timestamp() + product_time
    brg = bearing_deg(home_lat, home_lon, lat[near], lon[near])
    return [
        (round(float(base + o), 2), round(float(d), 2), round(float(b), 1))
        for o, d, b in zip(offs[near], dist[near], brg, strict=True)
    ]


def download_flashes(
    s3: Any, cfg: Config, keys: Sequence[str]
) -> list[Flash]:
    g = cfg.glm
    max_km = max(g.rings_km)

    def one(key: str) -> list[Flash]:
        body = s3.get_object(Bucket=g.bucket, Key=key)["Body"].read()
        return extract_flashes(body, cfg.location.lat, cfg.location.lon, max_km, g.good_quality_only)

    flashes: list[Flash] = []
    with ThreadPoolExecutor(max_workers=g.download_workers) as pool:
        for chunk in pool.map(one, keys):
            flashes.extend(chunk)
    return flashes


# --------------------------------------------------------------------------- windows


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
        rings = ", ".join(f"≤{r:g}km:{c}" for r, c in sorted(self.counts.items()))
        near = (
            f"nearest {self.nearest_km:.0f} km {compass_es(self.nearest_bearing or 0)}"
            if self.nearest_km is not None
            else "no flashes"
        )
        return f"[{rings}] {near}"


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


@dataclass
class GlmReading:
    data_time: datetime  # end of the newest file processed
    current: WindowStats
    previous: WindowStats
    files_downloaded: int
    stale: bool = False
    # Updated cache, applied to state only if the whole run succeeds.
    last_key: str | None = None
    flashes: list[Flash] = field(default_factory=list)

    def summary(self) -> str:
        age = "STALE " if self.stale else ""
        return (
            f"{age}data to {self.data_time:%H:%M:%SZ}, {self.files_downloaded} new files | "
            f"now {self.current.describe()} | prev {self.previous.describe()}"
        )


def fetch(
    cfg: Config, glm_state: dict[str, Any], now: datetime, s3: Any | None = None
) -> GlmReading:
    """Incremental fetch: download files newer than glm_state['last_key'] (max lookback)."""
    g = cfg.glm
    s3 = s3 or make_s3_client()
    start = now - timedelta(minutes=g.lookback_minutes)
    last_key: str | None = glm_state.get("last_key")
    if last_key and key_start_time(last_key) < start:
        last_key = None  # too old; fall back to the lookback window
    keys = list_keys(s3, g.bucket, g.product, start, now + timedelta(minutes=1), after_key=last_key)
    log.info("glm: %d new files to download", len(keys))

    new_flashes = download_flashes(s3, cfg, keys)
    newest_key = keys[-1] if keys else glm_state.get("last_key")
    if newest_key:
        # Each file covers 20 s; use file start + 20 s as "data now".
        data_time = key_start_time(newest_key) + timedelta(seconds=20)
    else:
        data_time = now
    stale = (now - data_time) > timedelta(minutes=g.max_data_age_minutes)
    if stale and not keys:
        raise RuntimeError(
            f"no GLM files newer than {data_time:%Y-%m-%d %H:%M}Z "
            f"(> {g.max_data_age_minutes} min old)"
        )

    keep_after = (data_time - timedelta(minutes=2 * g.window_minutes + 5)).timestamp()
    cached = [tuple(f) for f in glm_state.get("flashes", [])]
    flashes = sorted({f for f in cached + new_flashes if f[0] > keep_after})  # type: ignore[misc]

    return GlmReading(
        data_time=data_time,
        current=window_stats(flashes, data_time, g.window_minutes, g.rings_km),
        previous=window_stats(
            flashes, data_time - timedelta(minutes=g.window_minutes), g.window_minutes, g.rings_km
        ),
        files_downloaded=len(keys),
        stale=stale,
        last_key=newest_key,
        flashes=flashes,  # type: ignore[arg-type]
    )
