from __future__ import annotations

import copy
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from weatheralert import rules
from weatheralert.config import Config
from weatheralert.history import MemoryHistory
from weatheralert.models import Observation, Severity, StationMeta
from weatheralert.panel import Hub, build_panel
from weatheralert.sources import dmh_emas

from conftest import FIXTURES, HOME

REAL = json.loads((FIXTURES / "emas_2026-12-09T1206Z.json").read_text())
SEQUENCE = json.loads((FIXTURES / "emas_gust_front_sequence.json").read_text())
CMN, AIRPORT, UNA, FECOPROD, UCA, PARIRI = (
    "0000086217", "0000086218", "0000086216", "4000086218", "0000086209", "0000086171",
)


class FakeSources:
    """DMH feed from a payload; every other source answers 404 (fails fast, no retries)."""

    def __init__(self, payload: dict) -> None:
        self.payload = payload

    def handler(self, request: httpx.Request) -> httpx.Response:
        if "meteorologia.gov.py" in request.url.host:
            return httpx.Response(200, json=self.payload)
        return httpx.Response(404)


def make_hub(cfg: Config, fake: FakeSources) -> Hub:
    cfg.emas.refresh_seconds = 0
    client = httpx.Client(transport=httpx.MockTransport(fake.handler))
    return Hub(cfg=cfg, client=client, history=MemoryHistory(timedelta(hours=48)))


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


def test_parse_real_feed() -> None:
    feed = dmh_emas.parse_payload(REAL)
    by_code = {s.meta.code: s for s in feed.stations}
    assert len(feed.stations) == 9
    cmn = by_code[CMN].latest
    raw = REAL["estaciones"][CMN]["ultima_observacion"]
    assert cmn.wind_kmh == pytest.approx(raw["velocidad_viento"]["valor"] * 3.6)  # m/s -> km/h
    assert cmn.qnh_hpa == raw["presion_qnh"]["valor"]
    assert by_code["0000086263"].latest is None and by_code["0000086263"].note == "sin datos"


def test_value_parsing_edge_cases() -> None:
    assert dmh_emas._speed_kmh({"valor": "Calmo", "unidad_medida": "m/s"}) == 0.0
    assert dmh_emas._speed_kmh({"valor": 10, "unidad_medida": "m/s"}) == 36.0
    assert dmh_emas._speed_kmh({"valor": 10, "unidad_medida": "km/h"}) == 10.0
    assert dmh_emas._speed_kmh({"valor": 10, "unidad_medida": "furlongs"}) is None
    assert dmh_emas._speed_kmh({"valor": None, "unidad_medida": "m/s"}) is None
    assert dmh_emas._pressure_hpa({"valor": 1006.3, "unidad_medida": ""}) == 1006.3
    assert dmh_emas._pressure_hpa({"valor": 0, "unidad_medida": ""}) is None  # sensor glitch
    assert dmh_emas._number({"valor": "12,5"}) == 12.5


def test_panel_picks_stations_by_distance_from_the_point(cfg: Config) -> None:
    hub = make_hub(cfg, FakeSources(REAL))
    p = build_panel(hub, *HOME, now=datetime(2026, 12, 9, 11, 50, tzinfo=UTC))
    # Within 25 km, nearest first; San Bernardino (28 km) and the Chaco station are out.
    assert [s["code"] for s in p["stations"]] == [FECOPROD, AIRPORT, CMN, UCA, UNA, PARIRI]
    assert [s["code"] for s in p["stations"] if not s["stale"]] == [CMN]  # 11:40Z obs, 10 min old
    assert p["stations_note"] == ""
    assert p["sources"]["estaciones"]["ok"] and not p["sources"]["rayos"]["ok"]  # others failed, page still renders
    assert p["forecast"]["error"]


def test_panel_far_from_stations_shows_nearest_without_alerting(cfg: Config) -> None:
    hub = make_hub(cfg, FakeSources(REAL))
    p = build_panel(hub, -23.4, -57.4, now=datetime(2026, 12, 9, 11, 50, tzinfo=UTC))  # Concepción
    assert len(p["stations"]) == 3 and all(s["dist_km"] > 25 for s in p["stations"])
    assert "más cercanas" in p["stations_note"]
    assert not any(a["key"] == "NOW" for a in p["alerts"])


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
    s = _series([(0, 30.0, 1005.0, 5, 0), (10, 25.0, 1005.4, 8, 0)])
    assert rules.station_events(_meta(), s, cfg, SINCE) == []


def test_gust_front_by_pressure_or_wind_spike(cfg: Config) -> None:
    by_pressure = _series([(0, 30.0, 1005.0, 5, 0), (10, 25.5, 1006.6, 10, 0)])
    [ev] = rules.station_events(_meta(), by_pressure, cfg, SINCE)
    assert ev.kind == "gust_front" and "+1.6 hPa" in ev.text and "−4.5 °C" in ev.text
    by_wind = _series([(0, 30.0, 1005.0, 5, 0), (10, 26.0, 1005.2, 35, 0)])
    [ev] = rules.station_events(_meta(), by_wind, cfg, SINCE)
    assert ev.kind == "gust_front" and "viento 5→35 km/h" in ev.text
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
    events = rules.station_events(_meta(), s, cfg, s[-1].obs_time)
    assert (max(e.severity for e in events) if events else None) == expected


def test_sustained_wind_thresholds(cfg: Config) -> None:
    for kmh, expected in ((49.9, None), (50.4, Severity.WARNING), (72.0, Severity.SEVERE)):
        evs = rules.station_events(_meta(), _series([(0, 25.0, 1005.0, kmh, 0)]), cfg, SINCE)
        assert (evs[0].severity if evs else None) == expected


# --------------------------------------------------------------------------- end-to-end sequence


def test_gust_front_sequence_end_to_end(cfg: Config) -> None:
    """Feed frames every 10 min through Hub -> history -> rules -> panel JSON."""
    fake = FakeSources(REAL)
    hub = make_hub(cfg, fake)
    timeline = {}
    for frame in SEQUENCE["frames"]:
        fake.payload = render_frame(frame)
        now = datetime.fromisoformat(frame["utc"]) + timedelta(minutes=3)  # feed delay
        p = build_panel(hub, *HOME, now=now)
        assert {s["code"] for s in p["stations"] if not s["stale"]} == set(SEQUENCE["stations"])
        now_alert = next((a for a in p["alerts"] if a["key"] == "NOW"), None)
        timeline[f"{now:%H:%M}"] = now_alert

    assert {t: (a["severity"] if a else None) for t, a in timeline.items()} == {
        "20:03": None,
        "20:13": None,
        "20:23": "warning",  # CMN gust front + 54 km/h
        "20:33": "severe",  # airport gust front 10 min later: 2 stations -> escalate
        "20:43": "severe",  # CMN 7.5 mm/10 min = 45 mm/h (raudales)
        "20:53": "severe",  # earlier events still within the freshness window
    }
    assert timeline["20:23"]["message"] == (
        "EMAs DMH: Centro Meteorológico Nacional (8 km) 17:20: "  # local time (UTC-3)
        "frente de ráfagas (−5.7 °C, +2.2 hPa, viento 13→54 km/h en 10 min); viento sostenido 54 km/h"
    )
    multi = timeline["20:33"]["message"]
    assert multi.startswith("EMAs DMH: 2 estaciones a la vez — ")
    assert "Aeropuerto Internacional Silvio…" in multi and "viento 7→40 km/h" in multi
    assert "lluvia torrencial, riesgo de raudales (7.5 mm en 10 min ≈ 45 mm/h; 12 mm en 1 h)" in timeline["20:43"]["message"]
    # History kept the whole sequence (6 frames x 3 stations) for the charts.
    series = hub.history.series(SEQUENCE["stations"], datetime(2026, 12, 8, tzinfo=UTC))
    assert sum(len(v) for v in series.values()) == 18
