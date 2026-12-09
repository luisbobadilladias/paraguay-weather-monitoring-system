from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from weatheralert.config import Config
from weatheralert.obsdb import ObsDB, Observation, StationMeta
from weatheralert.state import SourceHealth, State
from weatheralert.views import build_menu_view, station_rows

NOW = datetime(2026, 12, 8, 20, 35, tzinfo=UTC)  # 17:35 in Asunción


def _state(minutes_ago: float = 2, level: str | None = "severe", metar_ok: bool = True) -> State:
    s = State()
    s.last_run = {
        "at": (NOW - timedelta(minutes=minutes_ago)).isoformat(),
        "level": level,
        "current_alerts": (
            [{"key": "NOW", "severity": level, "title": "⛈️ Tiempo severo ahora", "message": "EMAs DMH: CMN ..."}]
            if level
            else []
        ),
        "sources": {
            "glm": {"ok": True, "summary": "data to 20:33Z", "error": ""},
            "metar": {"ok": metar_ok, "summary": "" if not metar_ok else "SGAS ...", "error": "" if metar_ok else "RuntimeError: 680 min old"},
        },
    }
    if not metar_ok:
        s.sources["metar"] = SourceHealth(consecutive_failures=4, last_error="680 min old")
    s.history = [
        {"at": (NOW - timedelta(minutes=12)).isoformat(), "key": "NOW", "severity": "warning",
         "title": "⛈️ Tiempo severo ahora", "message": "frente de ráfagas", "via": ["macos", "ntfy"], "suppressed": False},
        {"at": (NOW - timedelta(minutes=2)).isoformat(), "key": "NOW", "severity": "severe",
         "title": "⛈️ Tiempo severo ahora", "message": "2 estaciones", "via": [], "suppressed": False},
    ]
    return s


def test_no_runs_yet(cfg: Config) -> None:
    v = build_menu_view(cfg, State(), NOW, [])
    assert v.title == "💤" and "install" in v.problems[0]


def test_severe_alert_view(cfg: Config) -> None:
    v = build_menu_view(cfg, _state(), NOW, [])
    assert v.title == "⛈️"
    assert v.header == "Última verificación 17:33 (hace 2 min)"  # local time
    assert v.alerts == ["[severo] ⛈️ Tiempo severo ahora — EMAs DMH: CMN ..."]
    assert v.recent[0].startswith("08/12 17:33") and v.recent[0].endswith("(no entregada)")  # newest first
    assert v.problems == []


def test_failing_source_and_quiet_conditions(cfg: Config) -> None:
    v = build_menu_view(cfg, _state(level=None, metar_ok=False), NOW, [])
    assert v.title == "🌤!" and v.alerts == ["Sin alertas activas"]
    assert "metar con error (4 seguidas)" in v.problems
    assert any(s.startswith("✗ metar") for s in v.sources)


def test_agent_not_running(cfg: Config) -> None:
    v = build_menu_view(cfg, _state(minutes_ago=40), NOW, [])
    assert v.title == "💤" and "no corre desde hace 40 min" in v.problems[0]


def test_station_rows_from_sqlite(cfg: Config) -> None:
    db = ObsDB.open(cfg.obs_db_path)
    near = StationMeta("0000086217", "Centro Meteorológico Nacional", "Asunción", "Central", -25.3, -57.5, 8.4)
    far = StationMeta("0000086222", "CNSB - San Bernardino", "San Bernardino", "Cordillera", -25.3, -57.3, 28.3)
    dead = StationMeta("4000086218", "Sede Central de Fecoprod", "Asunción", "Central", -25.26, -57.57, 0.6)
    db.upsert_stations([near, far, dead], NOW)
    t = NOW - timedelta(minutes=5)
    db.insert_observations(
        [
            Observation(near.code, t - timedelta(minutes=10), 30.0, 60, None, 1004.0, 1.5, 180, 10.0),
            Observation(near.code, t, 24.5, 90, None, 1006.8, 4.2, 200, 32.4),
            Observation(far.code, t, 31.0, 50, None, 1004.0, 0.0, 90, 5.0),
        ],
        NOW,
    )
    db.close()
    rows = station_rows(cfg, NOW)
    assert [r.name for r in rows] == ["Sede Central de Fecoprod", "Centro Meteorológico Nacional"]  # 25 km radius
    assert rows[0].text == "sin datos en 48 h"
    cmn = rows[1]
    assert not cmn.stale and cmn.age_min == 5
    assert cmn.text == "24.5°C  90%  QNH 1006.8  viento 32 km/h  lluvia 4.2 mm/10min, 5.7 mm/1h"
    v = build_menu_view(cfg, _state(), NOW, rows)
    assert v.stations[1].startswith("Centro Meteorológico Nacional · 8 km · 17:30: 24.5°C")


def test_menubar_items_build_without_gui(cfg: Config, monkeypatch) -> None:
    """Build the rumps menu items from a view without starting the event loop."""
    rumps = pytest.importorskip("rumps")
    from weatheralert import menubar

    captured = {}

    class FakeApp(rumps.App):
        def run(self, **_kw):  # don't enter the Cocoa run loop
            captured["app"] = self

    monkeypatch.setattr(rumps, "App", FakeApp)
    from weatheralert import dashboard

    monkeypatch.setattr(dashboard, "start_in_background", lambda *_a, **_k: None)  # no real port in tests
    cfg.state_path.parent.mkdir(parents=True, exist_ok=True)
    _state().save(cfg.state_path)
    monkeypatch.setattr(menubar, "load_view", lambda _cfg: build_menu_view(cfg, _state(), NOW, []))
    menubar.run(None)
    app = captured["app"]
    assert app.title == "⛈️"
    titles = list(app.menu.keys())
    assert titles[0].startswith("Última verificación")
    for expected in ("Fuentes", "Estaciones DMH cercanas", "Alertas recientes", "Abrir panel (radar y gráficos)",
                     "Verificar ahora", "Salir"):
        assert expected in titles
    app.timer.stop()
