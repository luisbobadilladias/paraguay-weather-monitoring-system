from __future__ import annotations

import json
import threading
import urllib.request
from datetime import UTC, datetime, timedelta

from weatheralert import dashboard
from weatheralert.config import Config
from weatheralert.geo import haversine_km
from weatheralert.obsdb import ObsDB, Observation, StationMeta
from weatheralert.state import SourceHealth, State

NOW = datetime(2026, 12, 8, 20, 35, tzinfo=UTC)


def _seed(cfg: Config) -> State:
    db = ObsDB.open(cfg.obs_db_path)
    db.upsert_stations(
        [
            StationMeta("A1", "Asunción - Centro", "Asunción", "Capital", -25.28, -57.63, 5.0),
            StationMeta("FAR", "Lejana", "x", "y", -26.5, -57.0, 150.0),  # outside the 25 km radius
        ],
        NOW,
    )
    db.insert_observations(
        [Observation("A1", NOW - timedelta(minutes=10 * k), temp_c=30 - k, qnh_hpa=1008, precip_mm=2.0, wind_kmh=20)
         for k in range(6)]
        + [Observation("A1", NOW - timedelta(hours=30), temp_c=20)],  # outside a 24 h window
        NOW,
    )
    db.close()
    s = State()
    s.glm = {"flashes": [[(NOW - timedelta(minutes=4)).timestamp(), 42.0, 135.0]]}
    s.last_run = {
        "at": (NOW - timedelta(minutes=1)).isoformat(), "level": "warning",
        "current_alerts": [{"key": "APPROACHING", "severity": "warning", "title": "⚡", "message": "a 42 km"}],
        "sources": {"metar": {"ok": False, "summary": "", "error": "stale"}},
    }
    s.sources["metar"] = SourceHealth(consecutive_failures=5)
    s.history = [{"at": NOW.isoformat(), "key": "X", "severity": "info", "title": "old", "message": "m", "via": ["ntfy"]},
                 {"at": NOW.isoformat(), "key": "Y", "severity": "warning", "title": "new", "message": "m", "via": []}]
    return s


def test_snapshot_contents(cfg: Config) -> None:
    snap = dashboard.build_snapshot(cfg, _seed(cfg), NOW, hours=24, forecast={"error": "offline"})
    json.dumps(snap)  # must be plain JSON

    assert [s["code"] for s in snap["stations"]] == ["A1"]  # radius filter
    a1 = snap["series"]["A1"]
    assert len(a1["t"]) == 6 and a1["t"] == sorted(a1["t"])  # 30 h-old row excluded, oldest first
    assert a1["rain_mm_h"][0] == 12.0  # 2 mm / 10 min -> 12 mm/h
    assert snap["stations"][0]["age_min"] == 0 and not snap["stations"][0]["stale"]

    (f,) = snap["flashes"]
    assert f["age_min"] == 4.0 and f["dist_km"] == 42.0
    assert abs(haversine_km(cfg.location.lat, cfg.location.lon, f["lat"], f["lon"]) - 42.0) < 0.5
    assert f["lat"] < cfg.location.lat and f["lon"] > cfg.location.lon  # bearing 135° = SE

    assert snap["run"]["sources"]["metar"]["failures"] == 5
    assert [h["title"] for h in snap["history"]] == ["new", "old"]  # newest first
    assert snap["forecast"] == {"error": "offline"}


def test_hours_clamped(cfg: Config) -> None:
    assert dashboard.build_snapshot(cfg, State(), NOW, hours=500)["hours"] == 48
    assert dashboard.build_snapshot(cfg, State(), NOW, hours=0)["hours"] == 1


def test_server_routes(cfg: Config, monkeypatch) -> None:
    _seed(cfg).save(cfg.state_path)
    monkeypatch.setattr(dashboard._ForecastCache, "_fetch", lambda self: {"error": "offline"})
    server = dashboard.make_server(cfg, port=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        page = urllib.request.urlopen(base + "/").read().decode()
        assert "leaflet" in page and "/api/snapshot" in page
        snap = json.loads(urllib.request.urlopen(base + "/api/snapshot?hours=6").read())
        assert snap["hours"] == 6 and snap["stations"][0]["code"] == "A1"
    finally:
        server.shutdown()
        server.server_close()
