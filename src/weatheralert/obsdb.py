"""SQLite time series for surface-station observations (DMH EMAs).

One row per (station, observation time); re-fetching the same observation is a no-op.
Rows older than the retention window are pruned on every write.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS ema_station (
    code        TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    city        TEXT,
    department  TEXT,
    lat         REAL NOT NULL,
    lon         REAL NOT NULL,
    dist_km     REAL NOT NULL,
    updated_utc INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS ema_obs (
    station     TEXT    NOT NULL,
    obs_utc     INTEGER NOT NULL,   -- epoch seconds
    temp_c      REAL,
    rh_pct      REAL,
    qfe_hpa     REAL,
    qnh_hpa     REAL,
    precip_mm   REAL,               -- amount in the 10-min interval ending at obs_utc
    wind_dir    REAL,
    wind_kmh    REAL,
    fetched_utc INTEGER NOT NULL,
    PRIMARY KEY (station, obs_utc)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS ema_obs_time ON ema_obs (obs_utc);
"""


@dataclass(frozen=True)
class Observation:
    station: str
    obs_time: datetime  # UTC
    temp_c: float | None = None
    rh_pct: float | None = None
    qfe_hpa: float | None = None
    qnh_hpa: float | None = None
    precip_mm: float | None = None
    wind_dir: float | None = None
    wind_kmh: float | None = None


@dataclass(frozen=True)
class StationMeta:
    code: str
    name: str
    city: str
    department: str
    lat: float
    lon: float
    dist_km: float

    @property
    def short_name(self) -> str:
        name = self.name.split(" - ")[0].strip()
        return name if len(name) <= 32 else name[:31].rstrip() + "…"


_OBS_COLS = ("temp_c", "rh_pct", "qfe_hpa", "qnh_hpa", "precip_mm", "wind_dir", "wind_kmh")


class ObsDB:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self.conn.executescript(SCHEMA)

    @classmethod
    def open(cls, path: Path) -> ObsDB:
        path.parent.mkdir(parents=True, exist_ok=True)
        # Used from the EMAs source thread; only one thread touches it at a time.
        conn = sqlite3.connect(path, timeout=10, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        return cls(conn)

    @classmethod
    def scratch_copy(cls, path: Path) -> ObsDB:
        """In-memory copy of the on-disk DB (for --dry-run: read history, never write it)."""
        mem = sqlite3.connect(":memory:", check_same_thread=False)
        if path.exists():
            src = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            try:
                src.backup(mem)
            finally:
                src.close()
        return cls(mem)

    def close(self) -> None:
        self.conn.close()

    # ------------------------------------------------------------------ writes

    def upsert_stations(self, stations: Iterable[StationMeta], now: datetime) -> None:
        ts = int(now.timestamp())
        self.conn.executemany(
            "INSERT INTO ema_station VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(code) DO UPDATE SET "
            "name=excluded.name, city=excluded.city, department=excluded.department, lat=excluded.lat, "
            "lon=excluded.lon, dist_km=excluded.dist_km, updated_utc=excluded.updated_utc",
            [(s.code, s.name, s.city, s.department, s.lat, s.lon, s.dist_km, ts) for s in stations],
        )
        self.conn.commit()

    def insert_observations(self, obs: Iterable[Observation], now: datetime) -> int:
        """INSERT OR IGNORE: returns how many rows were new."""
        before = self.conn.total_changes
        self.conn.executemany(
            f"INSERT OR IGNORE INTO ema_obs (station, obs_utc, {', '.join(_OBS_COLS)}, fetched_utc) "
            f"VALUES (?, ?, {', '.join('?' * len(_OBS_COLS))}, ?)",
            [
                (o.station, int(o.obs_time.timestamp()), *(getattr(o, c) for c in _OBS_COLS), int(now.timestamp()))
                for o in obs
            ],
        )
        self.conn.commit()
        return self.conn.total_changes - before

    def prune(self, now: datetime, retention: timedelta) -> int:
        cur = self.conn.execute("DELETE FROM ema_obs WHERE obs_utc < ?", (int((now - retention).timestamp()),))
        self.conn.commit()
        return cur.rowcount

    # ------------------------------------------------------------------ reads

    def series(self, stations: Sequence[str], since: datetime) -> dict[str, list[Observation]]:
        """Observations per station with obs_time >= since, oldest first."""
        out: dict[str, list[Observation]] = {s: [] for s in stations}
        if not stations:
            return out
        rows = self.conn.execute(
            f"SELECT station, obs_utc, {', '.join(_OBS_COLS)} FROM ema_obs "
            f"WHERE obs_utc >= ? AND station IN ({', '.join('?' * len(stations))}) ORDER BY station, obs_utc",
            (int(since.timestamp()), *stations),
        )
        for station, ts, *vals in rows:
            out[station].append(Observation(station, datetime.fromtimestamp(ts, UTC), *vals))
        return out

    def stations(self, codes: Sequence[str] | None = None) -> list[StationMeta]:
        q = "SELECT code, name, city, department, lat, lon, dist_km FROM ema_station"
        args: tuple = ()
        if codes is not None:
            q += f" WHERE code IN ({', '.join('?' * len(codes))})"
            args = tuple(codes)
        return [StationMeta(*row) for row in self.conn.execute(q + " ORDER BY dist_km", args)]

    def count(self) -> int:
        return int(self.conn.execute("SELECT COUNT(*) FROM ema_obs").fetchone()[0])
