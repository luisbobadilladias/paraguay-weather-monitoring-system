from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from weatheralert import rules
from weatheralert.config import Config
from weatheralert.models import AlertType, Severity
from weatheralert.sources import dmh, metar, openmeteo
from weatheralert.sources.glm import WindowStats

from conftest import FIXTURES, load_json

TZ = ZoneInfo("America/Asuncion")


# --------------------------------------------------------------------------- forecast


def _hour(h: int, **kw) -> openmeteo.ForecastHour:
    base = dict(cape=500.0, lifted_index=0.0, gust_kmh=20.0, precip_mm=0.0, weather_code=3)
    base.update(kw)
    return openmeteo.ForecastHour(time=datetime(2026, 12, 9, h, tzinfo=TZ), **base)


def test_forecast_recorded_payload_flags_convective_risk(cfg: Config) -> None:
    # Recorded 2026-12-09 08:00 local: CAPE 1940 J/kg with WMO 95 at 12:00.
    reading = openmeteo.parse(load_json("openmeteo_2026-12-09.json"), TZ)
    assert len(reading.hours) == 12
    ev = rules.evaluate_forecast(reading, cfg)
    assert ev.alert is not None
    assert ev.alert.severity == Severity.WARNING
    assert "CAPE" in ev.alert.message


@pytest.mark.parametrize(
    ("hour", "expected"),
    [
        (_hour(14, gust_kmh=65), Severity.WARNING),
        (_hour(14, precip_mm=25), Severity.WARNING),
        (_hour(14, cape=2000, weather_code=95), Severity.WARNING),
        (_hour(14, cape=2000, weather_code=96), Severity.SEVERE),  # hail
        (_hour(14, gust_kmh=95), Severity.SEVERE),
        (_hour(14, cape=1400, weather_code=95), None),  # CAPE below threshold
        (_hour(14, cape=3000, weather_code=80), None),  # unstable but no thunder code
        (_hour(14, gust_kmh=59.9), None),
    ],
)
def test_forecast_thresholds(cfg: Config, hour, expected) -> None:
    ev = rules.evaluate_forecast(openmeteo.ForecastReading([hour]), cfg)
    assert (ev.alert.severity if ev.alert else None) == expected


def test_forecast_only_looks_at_risk_window(cfg: Config) -> None:
    hours = [_hour(8 + i) for i in range(12)]
    hours[7] = _hour(15, gust_kmh=80)  # 7 h ahead: outside the 6 h window
    assert rules.evaluate_forecast(openmeteo.ForecastReading(hours), cfg).alert is None
    hours[5] = _hour(13, gust_kmh=80)
    alert = rules.evaluate_forecast(openmeteo.ForecastReading(hours), cfg).alert
    assert alert is not None and "A las 13h" in alert.message and "80 km/h" in alert.message


# --------------------------------------------------------------------------- METAR


def _metar_item(raw: str, wx: str | None = None, gust: int | None = None, age_min: int = 10) -> dict:
    return {
        "icaoId": "SGAS",
        "obsTime": int((datetime(2026, 12, 9, 1, tzinfo=UTC) - timedelta(minutes=age_min)).timestamp()),
        "rawOb": raw,
        "wxString": wx,
        "wgst": gust,
        "wspd": 10,
    }


NOW = datetime(2026, 12, 9, 1, tzinfo=UTC)


def test_metar_recorded_speci_tsra_with_gusts(cfg: Config) -> None:
    item = load_json("metar_sgas_2026-12-09.json")[0]  # SPECI ... 07025G40KT 6000 TSRA ...
    obs = datetime.fromtimestamp(item["obsTime"], UTC)
    r = metar.parse(item, cfg, obs + timedelta(minutes=5))
    assert r.flags == ["TS", "GUST"]
    alert = rules.evaluate_metar(r, cfg).alert
    assert alert is not None and alert.severity == Severity.WARNING
    assert alert.message == "SGAS 00:56Z: Tormenta eléctrica, ráfagas 40 kt (74 km/h)"


@pytest.mark.parametrize(
    ("raw", "wx", "gust", "flags", "severity"),
    [
        ("SGAS 090100Z 18010KT 9999 VCTS SCT030CB 30/20 Q1005", "VCTS", None, ["VCTS"], Severity.INFO),
        ("SGAS 090100Z 18010KT 3000 +TSRAGR BKN010CB 22/20 Q1005", "+TSRAGR", None, ["TS", "+RA", "GR"], Severity.SEVERE),
        ("SGAS 090100Z 18010KT 4000 +RA BKN010 22/20 Q1005", "+RA", None, ["+RA"], Severity.WARNING),
        ("SGAS 090100Z 18030G55KT 9999 SQ SCT030 25/20 Q1005", "SQ", 55, ["SQ", "GUST"], Severity.SEVERE),
        ("SGAS 090100Z 18010KT 9999 TSGS SCT030CB 25/20 Q1005", "TSGS", None, ["TS", "GS"], Severity.WARNING),
        ("SGAS 090100Z 18010KT 9999 -RA SCT030 25/20 Q1005", "-RA", None, [], None),
        ("SGAS 090100Z 18012G25KT 9999 SCT030 25/20 Q1005 RETS", None, 25, [], None),
    ],
)
def test_metar_flags(cfg: Config, raw, wx, gust, flags, severity) -> None:
    r = metar.parse(_metar_item(raw, wx, gust), cfg, NOW)
    assert r.flags == flags
    alert = rules.evaluate_metar(r, cfg).alert
    assert (alert.severity if alert else None) == severity


def test_metar_parses_raw_when_wxstring_missing(cfg: Config) -> None:
    raw = "METAR SGAS 090100Z 22035G48KT 2000 +TSRA BKN008CB 20/19 Q1004 RMK VCSH"
    r = metar.parse(_metar_item(raw, wx=None, gust=None), cfg, NOW)
    assert r.wx_tokens == ["+TSRA"]
    assert r.gust_kt == 48
    assert r.flags == ["TS", "+RA", "GUST"]


def test_metar_stale_observation_has_no_flags(cfg: Config) -> None:
    r = metar.parse(_metar_item("SGAS 090100Z 18010KT 9999 TS SCT030CB", "TS", age_min=200), cfg, NOW)
    assert r.stale and r.flags == []


# --------------------------------------------------------------------------- GLM thresholds


def _stats(c20: int, c50: int, c100: int, nearest: float | None, bearing: float = 270) -> WindowStats:
    return WindowStats(
        end=NOW, minutes=10, counts={20.0: c20, 50.0: c50, 100.0: c100},
        nearest_km=nearest, nearest_bearing=bearing,
    )


def test_glm_needs_min_flashes_and_trend(cfg: Config) -> None:
    prev = _stats(0, 2, 30, 45)
    assert rules.evaluate_glm(_stats(0, 4, 40, 35), prev, cfg).alert is None  # < 5 flashes
    steady = rules.evaluate_glm(_stats(0, 6, 40, 44), _stats(0, 6, 40, 45), cfg)
    assert steady.alert is None and steady.active  # in ring but not worsening
    ev = rules.evaluate_glm(_stats(0, 6, 42, 35), prev, cfg)
    assert ev.alert and ev.alert.severity == Severity.WARNING
    assert ev.alert.message == "⚡ Tormenta a 35 km al O, acercándose — 42 rayos en 10 min (≤100 km)"


def test_glm_escalates_inside_20km(cfg: Config) -> None:
    ev = rules.evaluate_glm(_stats(1, 9, 50, 18, bearing=300), _stats(0, 5, 40, 30), cfg)
    assert ev.alert and ev.alert.severity == Severity.SEVERE
    assert ev.alert.message.startswith("⚡ Rayos a 18 km (NO), acercándose")


def test_glm_overhead_is_severe_without_trend(cfg: Config) -> None:
    ev = rules.evaluate_glm(_stats(5, 20, 60, 3), _stats(8, 30, 80, 2), cfg)
    assert ev.alert and ev.alert.severity == Severity.SEVERE
    assert "tormenta sobre la zona" in ev.alert.message


# --------------------------------------------------------------------------- DMH


def test_dmh_aviso_mentioning_central(cfg: Config) -> None:
    html = (FIXTURES / "dmh_aviso_central.html").read_text()
    [b] = dmh.parse_page(html, "https://www.meteorologia.gov.py/avisos/", cfg.dmh.keywords)
    assert b.kind == "aviso" and b.mentions_home
    assert b.date == "08/12/2026" and b.issued == "21:15:02"
    assert b.phenomenon.startswith("Tormentas eléctricas fuertes")
    [ev] = rules.evaluate_dmh(dmh.DmhReading([b]), cfg)
    assert ev.alert and ev.alert.dedupe_id == b.id and ev.key == f"{AlertType.OFFICIAL}:aviso"


def test_dmh_aviso_elsewhere_is_ignored(cfg: Config) -> None:
    html = (FIXTURES / "dmh_aviso_central.html").read_text()
    html = html.replace("Presidente Hayes, Central, Cordillera, Paraguarí y Asunción", "Alto Paraguay, Boquerón")
    [b] = dmh.parse_page(html, "u", cfg.dmh.keywords)
    assert not b.mentions_home
    assert rules.evaluate_dmh(dmh.DmhReading([b]), cfg) == []


def test_dmh_unknown_layout_raises(cfg: Config) -> None:
    with pytest.raises(ValueError):
        dmh.parse_page("<html><body><p>Mantenimiento</p></body></html>", "u", cfg.dmh.keywords)
