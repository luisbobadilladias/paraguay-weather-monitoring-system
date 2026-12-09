from __future__ import annotations

import copy
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from weatheralert import dispatch, rules, runner
from weatheralert.config import Config
from weatheralert.models import Alert, AlertType, Evaluation, Severity
from weatheralert.obsdb import ObsDB, Observation, StationMeta
from weatheralert.sources import dmh_emas
from weatheralert.state import State

from conftest import FIXTURES

REAL = json.loads((FIXTURES / "emas_2026-12-09T1206Z.json").read_text())
SEQUENCE = json.loads((FIXTURES / "emas_gust_front_sequence.json").read_text())
CMN, AIRPORT, UNA, FECOPROD = "0000086217", "0000086218", "0000086216", "4000086218"


@pytest.fixture
def db(tmp_path: Path):
    d = ObsDB.open(tmp_path / "obs.sqlite")
    yield d
    d.close()


def client_for(payload: dict) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, json=payload)))


def render_frame(frame: dict) -> dict:
    """Full feed payload: the real 2026-12-09 feed with the sequence's stations overwritten."""
    payload = copy.deepcopy(REAL)
    when = datetime.fromisoformat(frame["utc"])
    payload["actualizado"] = {"utc": frame["utc"], "local": (when - timedelta(hours=3)).isoformat()}
    for code, v in frame["obs"].items():
        st = payload["estaciones"][code]
        st["tiene_datos"] = "si"
        o = st["ultima_observacion"]
        o["fecha"] = {"utc": frame["utc"], "local": (when - timedelta(hours=3)).isoformat()}
        o["temperatura_aire"]["valor"] = v["t"]
        o["presion_qnh"]["valor"] = v["qnh"]
        o["velocidad_viento"]["valor"] = v["wind"]  # m/s, as in the real feed
        o["precipitacion"]["valor"] = v["rain"]
    return payload


# --------------------------------------------------------------------------- parsing / selection


def test_real_feed_station_selection(cfg: Config) -> None:
    now = datetime(2026, 12, 9, 11, 50, tzinfo=UTC)
    _, stations = dmh_emas.parse_payload(REAL, cfg, now)
    by_code = {s.meta.code: s for s in stations}
    # Within 25 km, nearest first; San Bernardino (28 km) and Bahía Negra are out.
    assert [s.meta.code for s in stations] == [FECOPROD, AIRPORT, CMN, "0000086209", UNA, "0000086171"]
    assert [s.meta.code for s in stations if s.fresh] == [CMN]  # 11:40Z obs, 10 min old
    assert "days old" in by_code[FECOPROD].skip_reason  # last obs Jan 2025
    assert "stale" in by_code[AIRPORT].skip_reason  # 11:00Z
    cmn = by_code[CMN].latest
    raw = REAL["estaciones"][CMN]["ultima_observacion"]
    assert cmn.wind_kmh == pytest.approx(raw["velocidad_viento"]["valor"] * 3.6)  # m/s -> km/h
    assert cmn.qnh_hpa == raw["presion_qnh"]["valor"]


def test_value_parsing_edge_cases() -> None:
    assert dmh_emas._speed_kmh({"valor": "Calmo", "unidad_medida": "m/s"}) == 0.0
    assert dmh_emas._speed_kmh({"valor": 10, "unidad_medida": "m/s"}) == 36.0
    assert dmh_emas._speed_kmh({"valor": 10, "unidad_medida": "km/h"}) == 10.0
    assert dmh_emas._speed_kmh({"valor": 10, "unidad_medida": "furlongs"}) is None
    assert dmh_emas._speed_kmh({"valor": None, "unidad_medida": "m/s"}) is None
    assert dmh_emas._pressure_hpa({"valor": 1006.3, "unidad_medida": ""}) == 1006.3
    assert dmh_emas._pressure_hpa({"valor": 0, "unidad_medida": ""}) is None  # sensor glitch
    assert dmh_emas._number({"valor": "12,5"}) == 12.5


def test_no_fresh_station_raises_but_still_stores(cfg: Config, db: ObsDB) -> None:
    now = datetime(2026, 12, 9, 12, 30, tzinfo=UTC)  # CMN 50 min old (> 45): nothing usable
    with pytest.raises(RuntimeError, match="freshest is Centro Meteorológico Nacional at 11:40Z"):
        dmh_emas.fetch(cfg, client_for(REAL), db, now)
    # Stored: airport, CMN, UCA, UNA. Fecoprod (Jan 2025) and Pariri (Nov 2026) are outside
    # the 48 h retention and never written.
    assert db.count() == 4


def test_dedupe_and_retention(cfg: Config, db: ObsDB) -> None:
    now = datetime(2026, 12, 9, 11, 50, tzinfo=UTC)
    r1 = dmh_emas.fetch(cfg, client_for(REAL), db, now)
    r2 = dmh_emas.fetch(cfg, client_for(REAL), db, now + timedelta(minutes=3))
    assert r1.new_rows == 4 and r2.new_rows == 0
    assert db.count() == 4
    assert db.prune(now + timedelta(hours=48, minutes=1), timedelta(hours=48)) >= 1
    assert all(o.obs_time >= now - timedelta(minutes=10) for o in db.series([CMN], now - timedelta(days=9))[CMN])


# --------------------------------------------------------------------------- rules


def _meta(code: str = CMN, dist: float = 8.4) -> StationMeta:
    return StationMeta(code, "Centro Meteorológico Nacional", "Asunción", "Central", -25.3, -57.5, dist)


def _series(rows: list[tuple[int, float | None, float | None, float | None, float | None]]) -> list[Observation]:
    """(minute, temp, qnh, wind_kmh, rain_mm)"""
    t0 = datetime(2026, 12, 8, 20, 0, tzinfo=UTC)
    return [
        Observation(CMN, t0 + timedelta(minutes=m), temp_c=t, qnh_hpa=q, wind_kmh=w, precip_mm=r)
        for m, t, q, w, r in rows
    ]


SINCE = datetime(2026, 12, 8, 19, 0, tzinfo=UTC)


def test_temperature_drop_alone_is_not_a_gust_front(cfg: Config) -> None:
    # Rain-cooled but calm, steady pressure: no gust-front signature.
    s = _series([(0, 30.0, 1005.0, 5, 0), (10, 25.0, 1005.4, 8, 0)])
    assert rules.station_events(_meta(), s, cfg, SINCE) == []


def test_gust_front_by_pressure_or_wind_spike(cfg: Config) -> None:
    by_pressure = _series([(0, 30.0, 1005.0, 5, 0), (10, 25.5, 1006.6, 10, 0)])
    [ev] = rules.station_events(_meta(), by_pressure, cfg, SINCE)
    assert ev.kind == "gust_front" and "+1.6 hPa" in ev.text and "−4.5 °C" in ev.text
    by_wind = _series([(0, 30.0, 1005.0, 5, 0), (10, 26.0, 1005.2, 35, 0)])
    [ev] = rules.station_events(_meta(), by_wind, cfg, SINCE)
    assert ev.kind == "gust_front" and "viento 5→35 km/h" in ev.text
    # A drop spread over more than the 15-min window doesn't count.
    slow = _series([(0, 30.0, 1005.0, 5, 0), (20, 25.0, 1007.0, 10, 0)])
    assert rules.station_events(_meta(), slow, cfg, SINCE) == []


@pytest.mark.parametrize(
    ("rains", "expected"),
    [
        ([0, 0, 3.3], None),  # 19.8 mm/h
        ([0, 0, 3.4], Severity.WARNING),  # 20.4 mm/h
        ([0, 0, 6.7], Severity.SEVERE),  # 40.2 mm/h -> raudales
        ([2, 5, 2, 5, 2, 5, 2], Severity.WARNING),  # last 10 min only 12 mm/h, but 21 mm in the last hour
    ],
)
def test_rain_rate(cfg: Config, rains: list[float], expected: Severity | None) -> None:
    s = _series([(10 * i, 25.0, 1005.0, 5, r) for i, r in enumerate(rains)])
    last = s[-1].obs_time
    events = rules.station_events(_meta(), s, cfg, last)
    assert (max(e.severity for e in events) if events else None) == expected


def test_sustained_wind_thresholds(cfg: Config) -> None:
    for kmh, expected in ((49.9, None), (50.4, Severity.WARNING), (72.0, Severity.SEVERE)):
        evs = rules.station_events(_meta(), _series([(0, 25.0, 1005.0, kmh, 0)]), cfg, SINCE)
        assert (evs[0].severity if evs else None) == expected


# --------------------------------------------------------------------------- end-to-end sequence


def test_gust_front_sequence_end_to_end(cfg: Config, db: ObsDB) -> None:
    """Feed frames every 10 min through fetch -> SQLite -> rules -> dispatch."""
    state = State()
    timeline = []
    for frame in SEQUENCE["frames"]:
        now = datetime.fromisoformat(frame["utc"]) + timedelta(minutes=3)  # feed delay
        reading = dmh_emas.fetch(cfg, client_for(render_frame(frame)), db, now)
        assert {s.meta.code for s in reading.fresh} == set(SEQUENCE["stations"])
        ev = rules.evaluate_emas(reading, cfg, now)
        p = dispatch.plan([ev], [], set(), state, now, cfg)
        for a in p.send:
            dispatch.mark_sent(a, state, now)
        timeline.append((f"{now:%H:%M}", ev, p.send))

    rule = {t: (ev.alert.severity if ev.alert else None) for t, ev, _ in timeline}
    assert rule == {
        "20:03": None,
        "20:13": None,
        "20:23": Severity.WARNING,  # CMN gust front + 54 km/h
        "20:33": Severity.SEVERE,  # airport gust front 10 min later: 2 stations -> escalate
        "20:43": Severity.SEVERE,  # CMN 7.5 mm/10 min = 45 mm/h (raudales)
        "20:53": Severity.SEVERE,  # 20:40 event still within the 20-min freshness window
    }
    sent = [(t, a.severity) for t, _, s in timeline for a in s]
    assert sent == [("20:23", Severity.WARNING), ("20:33", Severity.SEVERE)]  # then cooldown

    first = timeline[2][1].alert
    assert first.message == (
        "EMAs DMH: Centro Meteorológico Nacional (8 km) 20:20Z: "
        "frente de ráfagas (−5.7 °C, +2.2 hPa, viento 13→54 km/h en 10 min); viento sostenido 54 km/h"
    )
    multi = timeline[3][1].alert
    assert multi.message.startswith("EMAs DMH: 2 estaciones a la vez — ")
    assert "Aeropuerto Internacional Silvio Pettirossi" not in multi.message  # name is shortened
    assert "Aeropuerto Internacional Silvio…" in multi.message and "viento 7→40 km/h" in multi.message
    assert "lluvia torrencial, riesgo de raudales (7.5 mm en 10 min ≈ 45 mm/h; 12 mm en 1 h)" in timeline[4][1].alert.message
    # 6 frames x 3 stations. The template's other stations are either too old or (UCA, 02:30Z
    # on Dec 9) in the future relative to these Dec-8 frames, so they're skipped, not stored.
    assert db.count() == 18


def test_now_alerts_from_metar_and_emas_merge(cfg: Config) -> None:
    t = datetime(2026, 12, 8, 20, 30, tzinfo=UTC)
    metar = Evaluation(AlertType.NOW, True, Alert(AlertType.NOW, Severity.WARNING, "⛈️", "SGAS 20:30Z: Tormenta eléctrica"))
    emas = Evaluation(AlertType.NOW, True, Alert(AlertType.NOW, Severity.SEVERE, "⛈️", "EMAs DMH: CMN ..."))
    p = dispatch.plan([metar, emas], [], set(), State(), t, cfg)
    [a] = p.send
    assert a.severity == Severity.SEVERE
    assert a.message == "EMAs DMH: CMN ... · SGAS 20:30Z: Tormenta eléctrica"


def test_dry_run_never_writes_the_db(cfg: Config, monkeypatch) -> None:
    for name in ("openmeteo", "glm", "metar"):
        getattr(cfg, name).enabled = False
    frame = SEQUENCE["frames"][0]
    now = datetime.fromisoformat(frame["utc"]) + timedelta(minutes=3)

    class Resp:
        def json(self) -> dict:
            return render_frame(frame)

    monkeypatch.setattr(dmh_emas, "http_get", lambda client, url, **kw: Resp())
    report = runner.run_once(cfg, dry_run=True, now=now)
    assert [o.ok for o in report.outcomes] == [True]
    assert not cfg.obs_db_path.exists()
    runner.run_once(cfg, dry_run=False, now=now)
    db = ObsDB.open(cfg.obs_db_path)
    assert db.count() == 3
    db.close()
