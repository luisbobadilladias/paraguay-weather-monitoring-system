from __future__ import annotations

import io
from datetime import UTC, datetime, timedelta

import h5py
import httpx
import numpy as np

from weatheralert.config import GlmConfig
from weatheralert.geo import compass_es, destination
from weatheralert.sources import glm

from conftest import HOME

PRODUCT_TIME = datetime(2026, 12, 9, 1, 0, tzinfo=UTC)
BOUNDS = glm.region_bounds(1.1)


def make_glm_file(
    points: list[tuple[float, float, float, int]], product_time: datetime = PRODUCT_TIME
) -> bytes:
    """In-memory HDF5 packed like real GLM-L2-LCFA files: (lat, lon, offset_s, quality)."""
    arr = np.array(points, dtype=np.float64).reshape(-1, 4)
    bio = io.BytesIO()
    with h5py.File(bio, "w") as f:
        f["flash_lat"] = arr[:, 0].astype(np.float32)
        f["flash_lon"] = arr[:, 1].astype(np.float32)
        # Real files: int16 + _Unsigned, scale 0.00038148, offset -5 s.
        scale, offset = np.float32(0.0003814756), np.float32(-5.0)
        packed = np.round((arr[:, 2] - offset) / scale).astype(np.uint16).view(np.int16)
        off = f.create_dataset("flash_time_offset_of_first_event", data=packed)
        off.attrs["scale_factor"] = np.array([scale])
        off.attrs["add_offset"] = np.array([offset])
        off.attrs["_Unsigned"] = np.bytes_(b"true")
        q = f.create_dataset("flash_quality_flag", data=arr[:, 3].astype(np.int16))
        q.attrs["_FillValue"] = np.array([-1], dtype=np.int16)
        q.attrs["_Unsigned"] = np.bytes_(b"true")
        f["product_time"] = np.float64((product_time - glm.J2000).total_seconds())
    return bio.getvalue()


def test_extract_keeps_region_and_quality() -> None:
    near = destination(*HOME, 315, 30)
    data = make_glm_file([
        (*near, -1.5, 0),
        (-10.0, -50.0, -1.0, 0),  # Brazil, far outside the region
        (*destination(*HOME, 0, 10), -0.5, 1),  # degraded quality
    ])
    flashes = glm.extract_region_flashes(data, BOUNDS, good_quality_only=True)
    assert len(flashes) == 1
    t, lat, lon = flashes[0]
    assert abs(t - (PRODUCT_TIME.timestamp() - 1.5)) < 0.01
    assert abs(lat - near[0]) < 1e-3 and abs(lon - near[1]) < 1e-3
    assert len(glm.extract_region_flashes(data, BOUNDS)) == 2  # default keeps degraded flashes


def test_extract_empty_file() -> None:
    assert glm.extract_region_flashes(make_glm_file([]), BOUNDS) == []


def test_flashes_near_distance_and_bearing() -> None:
    t = PRODUCT_TIME.timestamp()
    region = [(t, *destination(*HOME, 315, 30)), (t, *destination(*HOME, 90, 150))]
    [(ft, d, b, _, _)] = glm.flashes_near(region, *HOME, 100)
    assert ft == t and abs(d - 30) < 0.1 and compass_es(b) == "NO"
    assert glm.flashes_near([], *HOME, 100) == []


def test_key_parsing_and_prefixes_across_midnight() -> None:
    key = "GLM-L2-LCFA/2026/343/11/OR_GLM-L2-LCFA_G19_s20263431100200_e20263431100400_c20263431100421.nc"
    assert glm.key_start_time(key) == datetime(2026, 12, 9, 11, 0, 20, tzinfo=UTC)
    start = datetime(2026, 12, 31, 23, 50, tzinfo=UTC)
    assert glm.hour_prefixes("GLM-L2-LCFA", start, start + timedelta(minutes=20)) == [
        "GLM-L2-LCFA/2026/365/23/",
        "GLM-L2-LCFA/2027/001/00/",
    ]


def test_window_stats_rings_and_bounds() -> None:
    ts = PRODUCT_TIME.timestamp()
    flashes = [(ts - 30, 10.0, 90.0), (ts - 300, 45.0, 180.0), (ts - 599, 80.0, 0.0), (ts - 601, 5.0, 0.0)]
    s = glm.window_stats(flashes, PRODUCT_TIME, 10, [20, 50, 100])
    assert s.counts == {20.0: 1, 50.0: 2, 100.0: 3}
    assert s.nearest_km == 10.0 and s.nearest_bearing == 90.0


# --------------------------------------------------------------------------- region cache


def _key(t: datetime) -> str:
    j = t.timetuple().tm_yday
    stamp = f"{t:%Y}{j:03d}{t:%H%M%S}0"
    return f"GLM-L2-LCFA/{t:%Y}/{j:03d}/{t:%H}/OR_GLM-L2-LCFA_G19_s{stamp}_e{stamp}_c{stamp}.nc"


class FakeBucket:
    """Serves S3 ListObjectsV2 XML and file bodies; records downloads."""

    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = files
        self.downloaded: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.lstrip("/")
        if not path:
            prefix = request.url.params["prefix"]
            keys = "".join(f"<Contents><Key>{k}</Key></Contents>" for k in sorted(self.files) if k.startswith(prefix))
            return httpx.Response(200, text=f"<ListBucketResult>{keys}<IsTruncated>false</IsTruncated></ListBucketResult>")
        self.downloaded.append(path)
        return httpx.Response(200, content=self.files[path])


def test_region_cache_downloads_only_new_files() -> None:
    g = GlmConfig(refresh_seconds=0)
    now = PRODUCT_TIME + timedelta(minutes=3)
    files = {}
    for i in range(-100, 9):  # 20-s files from ~33 min ago to now
        t = PRODUCT_TIME + timedelta(seconds=20 * i)
        files[_key(t)] = make_glm_file([(*destination(*HOME, 270, 40), 1.0, 0)], product_time=t)
    bucket = FakeBucket(files)
    client = httpx.Client(transport=httpx.MockTransport(bucket.handler))
    cache = glm.RegionCache(g)

    s1 = cache.get(client, now)
    assert s1.files_fetched == 90  # 30-min window at 3 files/min
    assert not s1.stale and len(s1.flashes) == 90

    for i in range(9, 24):  # five minutes later: 15 new files
        files[_key(PRODUCT_TIME + timedelta(seconds=20 * i))] = make_glm_file([])
    bucket.downloaded.clear()
    s2 = cache.get(client, now + timedelta(minutes=5))
    assert s2.files_fetched == 15 and len(bucket.downloaded) == 15
    assert len(s2.flashes) == 75  # 15 oldest files fell out of the 30-min window


def test_region_cache_reuses_snapshot_within_refresh_interval() -> None:
    files = {_key(PRODUCT_TIME): make_glm_file([])}
    bucket = FakeBucket(files)
    client = httpx.Client(transport=httpx.MockTransport(bucket.handler))
    cache = glm.RegionCache(GlmConfig(refresh_seconds=60))
    a = cache.get(client, PRODUCT_TIME + timedelta(seconds=30))
    b = cache.get(client, PRODUCT_TIME + timedelta(seconds=40))
    assert a is b and len(bucket.downloaded) == 1
