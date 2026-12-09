from __future__ import annotations

from datetime import UTC, datetime, timedelta

import io

import h5py
import numpy as np

from weatheralert.geo import compass_es, destination, haversine_km
from weatheralert.sources import glm

from conftest import HOME

PRODUCT_TIME = datetime(2026, 12, 9, 1, 0, tzinfo=UTC)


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


def test_extract_flashes_filters_distance_and_quality() -> None:
    near = destination(*HOME, 315, 30)  # 30 km NW
    far = destination(*HOME, 90, 150)  # 150 km E
    data = make_glm_file(
        [(*near, -1.5, 0), (*far, -1.0, 0), (*destination(*HOME, 0, 10), -0.5, 1)]  # last: bad quality
    )
    flashes = glm.extract_flashes(data, *HOME, max_km=100, good_quality_only=True)
    assert len(flashes) == 1
    t, d, b = flashes[0]
    assert abs(t - (PRODUCT_TIME.timestamp() - 1.5)) < 0.01
    assert abs(d - 30) < 0.1 and compass_es(b) == "NO"
    assert len(glm.extract_flashes(data, *HOME, max_km=100)) == 2  # default keeps degraded flashes


def test_extract_flashes_empty_file() -> None:
    assert glm.extract_flashes(make_glm_file([]), *HOME, max_km=100) == []


def test_key_parsing_and_prefixes_across_midnight() -> None:
    key = "GLM-L2-LCFA/2026/343/11/OR_GLM-L2-LCFA_G19_s20263431100200_e20263431100400_c20263431100421.nc"
    assert glm.key_start_time(key) == datetime(2026, 12, 9, 11, 0, 20, tzinfo=UTC)
    start = datetime(2026, 12, 31, 23, 50, tzinfo=UTC)
    assert glm.hour_prefixes("GLM-L2-LCFA", start, start + timedelta(minutes=20)) == [
        "GLM-L2-LCFA/2026/365/23/",
        "GLM-L2-LCFA/2027/001/00/",
    ]


def test_window_stats_rings_and_bounds() -> None:
    end = PRODUCT_TIME
    ts = end.timestamp()
    flashes = [(ts - 30, 10.0, 90.0), (ts - 300, 45.0, 180.0), (ts - 599, 80.0, 0.0), (ts - 601, 5.0, 0.0)]
    s = glm.window_stats(flashes, end, 10, [20, 50, 100])
    assert s.counts == {20.0: 1, 50.0: 2, 100.0: 3}
    assert s.nearest_km == 10.0 and s.nearest_bearing == 90.0


class FakeS3:
    """Serves synthetic GLM files; records which keys were downloaded."""

    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = files
        self.downloaded: list[str] = []

    def get_paginator(self, _name: str):
        s3 = self

        class P:
            def paginate(self, Bucket: str, Prefix: str, StartAfter: str = ""):
                keys = sorted(k for k in s3.files if k.startswith(Prefix) and k > StartAfter)
                yield {"Contents": [{"Key": k} for k in keys]}

        return P()

    def get_object(self, Bucket: str, Key: str):
        self.downloaded.append(Key)
        body = self.files[Key]

        class B:
            def read(self) -> bytes:
                return body

        return {"Body": B()}


def _key(t: datetime) -> str:
    j = t.timetuple().tm_yday
    stamp = f"{t:%Y}{j:03d}{t:%H%M%S}0"
    return f"GLM-L2-LCFA/{t:%Y}/{j:03d}/{t:%H}/OR_GLM-L2-LCFA_G19_s{stamp}_e{stamp}_c{stamp}.nc"


def test_incremental_fetch_downloads_only_new_files(cfg) -> None:
    now = PRODUCT_TIME + timedelta(minutes=3)
    files = {}
    for i in range(-90, 9):  # 20-s files from 30 min ago to now
        t = PRODUCT_TIME + timedelta(seconds=20 * i)
        files[_key(t)] = make_glm_file([(*destination(*HOME, 270, 40), 1.0, 0)], product_time=t)
    s3 = FakeS3(files)

    r1 = glm.fetch(cfg, {}, now, s3=s3)
    assert r1.files_downloaded == 60  # 20-min lookback at 3 files/min
    state = {"last_key": r1.last_key, "flashes": r1.flashes}

    # Five minutes later: 15 new files appear; only those are downloaded.
    for i in range(9, 24):
        files[_key(PRODUCT_TIME + timedelta(seconds=20 * i))] = make_glm_file([])
    s3.downloaded.clear()
    r2 = glm.fetch(cfg, state, now + timedelta(minutes=5), s3=s3)
    assert r2.files_downloaded == 15 and len(s3.downloaded) == 15
    assert r2.previous.count(50) > 0  # history came from the cached flashes
    assert all(abs(f[1] - float(haversine_km(*HOME, *destination(*HOME, 270, 40)))) < 0.1 for f in r2.flashes)
