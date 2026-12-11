from __future__ import annotations

import json
import random
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from weatheralert.config import DEFAULT_LAT, DEFAULT_LON, Config
from weatheralert.geo import bearing_deg, destination, haversine_km

FIXTURES = Path(__file__).parent / "fixtures"
HOME = (DEFAULT_LAT, DEFAULT_LON)  # any point works; Asunción centre matches the recorded fixtures


@pytest.fixture
def cfg() -> Config:
    return Config()


def load_json(name: str):
    return json.loads((FIXTURES / name).read_text())


def storm_cell_flashes(
    t0: datetime,
    *,
    start_km: float = 120.0,
    from_bearing: float = 270.0,  # cell starts west of the point...
    speed_kmh: float = 45.0,  # ...and moves east, straight over it
    end_km_past: float = 40.0,  # dies this far past the point
    flashes_per_min: int = 8,
    spread_km: float = 4.0,
    seed: int = 7,
) -> list[tuple[float, float, float]]:
    """Synthetic GLM flashes (epoch, dist_km, bearing) from one cell tracking toward the point."""
    rng = random.Random(seed)
    total_km = start_km + end_km_past
    duration_min = int(total_km / (speed_kmh / 60))
    flashes = []
    for minute in range(duration_min):
        travelled = minute * speed_kmh / 60
        offset = start_km - travelled  # >0: still upstream (west); <0: past the point (east)
        bearing = from_bearing if offset >= 0 else (from_bearing + 180) % 360
        clat, clon = destination(*HOME, bearing, abs(offset))
        for _ in range(flashes_per_min):
            flat, flon = destination(clat, clon, rng.uniform(0, 360), abs(rng.gauss(0, spread_km)))
            t = t0 + timedelta(minutes=minute, seconds=rng.uniform(0, 60))
            d = float(haversine_km(*HOME, flat, flon))
            b = float(bearing_deg(*HOME, flat, flon))
            flashes.append((t.timestamp(), d, b))
    return flashes


@pytest.fixture
def t0() -> datetime:
    return datetime(2026, 12, 8, 22, 0, tzinfo=UTC)
