"""Everything the page shows for one point, as plain JSON.

Source data is shared between visitors through in-process caches (`Hub`): lightning over all of
Paraguay (refreshed at most every minute), the DMH station feed (every 2 min, which also
appends to the station history), and forecasts per ~5 km cell (every 10 min). A request
only does per-point work on top of that: distances, nearby stations and the alert rules.
"""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo
from typing import Any

import httpx

from weatheralert import rules
from weatheralert.config import TIMEZONE, Config
from weatheralert.geo import haversine_km
from weatheralert.history import History, from_env
from weatheralert.models import AlertType, Observation, Severity, StationMeta
from weatheralert.sources import dmh_emas, glm, make_client, openmeteo

log = logging.getLogger(__name__)

MAX_HOURS = 48
FUTURE_TOLERANCE = timedelta(minutes=5)
TZ = ZoneInfo(TIMEZONE)


def _ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def _err(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"[:300]


# --------------------------------------------------------------------------- shared caches


@dataclass
class StationData:
    feed: dmh_emas.Feed
    series: dict[str, list[Observation]]  # every station, last retention_hours


@dataclass
class _Slot:
    at: float = 0.0
    value: Any = None
    error: str | None = None


@dataclass
class Hub:
    cfg: Config = field(default_factory=Config)
    client: httpx.Client | None = None
    history: History | None = None

    def __post_init__(self) -> None:
        self.client = self.client or make_client(self.cfg.http_timeout_s, self.cfg.http_connect_timeout_s)
        self.history = self.history or from_env(timedelta(hours=self.cfg.emas.retention_hours))
        self.lightning = glm.RegionCache(self.cfg.glm)
        self._emas = _Slot()
        self._emas_lock = threading.Lock()
        self._forecasts: dict[tuple[float, float], _Slot] = {}
        self._fc_lock = threading.Lock()

    # -- DMH stations --------------------------------------------------------------

    def stations(self, now: datetime) -> StationData:
        e = self.cfg.emas
        with self._emas_lock:
            slot = self._emas
            if slot.value is None or time.monotonic() - slot.at >= e.refresh_seconds:
                try:
                    slot.value = self._refresh_stations(now)
                    slot.error = None
                except Exception as exc:  # noqa: BLE001 - keep serving the last good copy
                    log.warning("emas: %s", exc)
                    slot.error = _err(exc)
                slot.at = time.monotonic()
            if slot.value is None:
                raise RuntimeError(slot.error or "sin datos")
            return slot.value

    def _refresh_stations(self, now: datetime) -> StationData:
        e = self.cfg.emas
        assert self.client is not None and self.history is not None
        feed = dmh_emas.fetch(e, self.client)
        retention = timedelta(hours=e.retention_hours)
        storable = [
            s.latest for s in feed.stations
            if s.latest is not None and now - retention <= s.latest.obs_time <= now + FUTURE_TOLERANCE
        ]
        self.history.add(storable, now)
        series = self.history.series([s.meta.code for s in feed.stations], now - retention)
        return StationData(feed, series)

    # -- forecast ------------------------------------------------------------------

    def forecast(self, lat: float, lon: float) -> openmeteo.ForecastReading:
        om = self.cfg.openmeteo
        cell = (round(lat / om.cell_deg) * om.cell_deg, round(lon / om.cell_deg) * om.cell_deg)
        with self._fc_lock:
            slot = self._forecasts.setdefault(cell, _Slot())
            if len(self._forecasts) > 2000:  # keep memory bounded
                oldest = sorted(self._forecasts, key=lambda k: self._forecasts[k].at)[:500]
                for k in oldest:
                    self._forecasts.pop(k, None)
        with self._fc_lock:
            fresh = slot.value is not None and time.monotonic() - slot.at < om.cache_minutes * 60
        if not fresh:
            assert self.client is not None
            value = openmeteo.fetch(om, self.client, *cell)
            with self._fc_lock:
                slot.value, slot.at = value, time.monotonic()
        return slot.value


_POOL = ThreadPoolExecutor(max_workers=8)


# --------------------------------------------------------------------------- per point


def _fmt(v: float | None, unit: str, digits: int = 1) -> str:
    return "S/D" if v is None else f"{v:.{digits}f}{unit}"


def _station_text(obs: list[Observation]) -> str:
    o = obs[-1]
    hour = sum(p.precip_mm or 0 for p in obs if p.obs_time > o.obs_time - timedelta(minutes=60))
    return (
        f"{_fmt(o.temp_c, '°C')}  {_fmt(o.rh_pct, '%', 0)}  QNH {_fmt(o.qnh_hpa, '')}  "
        f"viento {_fmt(o.wind_kmh, ' km/h', 0)}  lluvia {_fmt(o.precip_mm, ' mm')}/10min, {hour:.1f} mm/1h"
    )


def _lightning_part(cfg: Config, snap: glm.RegionSnapshot, lat: float, lon: float, now: datetime) -> dict:
    g = cfg.glm
    near = glm.flashes_near(snap.flashes, lat, lon, max(g.rings_km))
    by_point = [(t, d, b) for t, d, b, _, _ in near]
    cur = glm.window_stats(by_point, snap.data_time, g.window_minutes, g.rings_km)
    prev = glm.window_stats(by_point, snap.data_time - timedelta(minutes=g.window_minutes), g.window_minutes, g.rings_km)
    ev = None if snap.stale else rules.evaluate_glm(cur, prev, cfg)
    age = (now - snap.data_time).total_seconds() / 60
    summary = f"datos hasta las {snap.data_time.astimezone(TZ):%H:%M} (hace {age:.0f} min) · últimos {g.window_minutes} min: {cur.describe()}"
    flashes = [
        {"t": int(t * 1000), "dist_km": round(d, 1), "bearing": round(b), "lat": round(la, 4),
         "lon": round(lo, 4), "age_min": round((now.timestamp() - t) / 60, 1)}
        for t, d, b, la, lo in near
    ]
    return {"eval": ev, "summary": ("DESACTUALIZADO " if snap.stale else "") + summary, "flashes": flashes}


def _stations_part(cfg: Config, data: StationData, lat: float, lon: float, now: datetime, hours: int) -> dict:
    e = cfg.emas
    placed = sorted(
        ((replace(s.meta, dist_km=round(float(haversine_km(lat, lon, s.meta.lat, s.meta.lon)), 1)), s)
         for s in data.feed.stations),
        key=lambda p: p[0].dist_km,
    )
    within = [p for p in placed if p[0].dist_km <= e.radius_km]
    shown = within or placed[: e.show_nearest]
    note = "" if within else (
        f"No hay estaciones de la DMH a menos de {e.radius_km:g} km; se muestran las más cercanas "
        "(no se usan para las alertas)."
    )

    fresh: list[StationMeta] = []
    out, series_out = [], {}
    since_chart = now - timedelta(hours=hours)
    for meta, fs in shown:
        obs = data.series.get(meta.code, [])
        latest = obs[-1] if obs else fs.latest
        if latest is None:
            row = {"obs_time": None, "age_min": None, "stale": True, "text": fs.note or "sin datos"}
        else:
            age = (now - latest.obs_time).total_seconds() / 60
            stale = age > e.max_age_minutes or latest.obs_time > now + FUTURE_TOLERANCE
            row = {"obs_time": _ms(latest.obs_time), "age_min": round(age), "stale": stale,
                   "text": _station_text(obs or [latest])}
            if not stale and meta.dist_km <= e.radius_km:
                fresh.append(meta)
        out.append({"code": meta.code, "name": meta.short_name, "full_name": meta.name, "dist_km": meta.dist_km,
                    "lat": meta.lat, "lon": meta.lon, **row})
        chart = [o for o in obs if o.obs_time >= since_chart]
        series_out[meta.code] = {
            "t": [_ms(o.obs_time) for o in chart],
            "temp_c": [o.temp_c for o in chart],
            "qnh_hpa": [o.qnh_hpa for o in chart],
            "wind_kmh": [o.wind_kmh for o in chart],
            # 10-min amount scaled to an hourly rate, the same reading the NOW rule uses.
            "rain_mm_h": [None if o.precip_mm is None else round(o.precip_mm * 6, 1) for o in chart],
        }

    ev = rules.evaluate_emas(fresh, data.series, cfg, now)
    n_fresh = sum(1 for s in out if not s["stale"])
    summary = f"{len(out)} estaciones mostradas, {n_fresh} al día"
    if within:
        summary += f" (en {e.radius_km:g} km: {len(fresh)} usadas para alertas)"
    return {"eval": ev, "summary": summary, "stations": out, "series": series_out, "note": note}


def _forecast_part(cfg: Config, reading: openmeteo.ForecastReading) -> dict:
    hrs = reading.hours
    return {
        "eval": rules.evaluate_forecast(reading, cfg),
        "summary": reading.summary(),
        "forecast": {
            "t": [_ms(h.time) for h in hrs],
            "cape": [h.cape for h in hrs],
            "gust_kmh": [h.gust_kmh for h in hrs],
            "precip_mm": [h.precip_mm for h in hrs],
            "weather_code": [h.weather_code for h in hrs],
        },
    }


def build_panel(hub: Hub, lat: float, lon: float, hours: int = 24, now: datetime | None = None) -> dict[str, Any]:
    cfg = hub.cfg
    now = now or datetime.now(UTC)
    hours = max(1, min(hours, MAX_HOURS, cfg.emas.retention_hours))
    assert hub.client is not None and hub.history is not None

    futures = {
        "rayos": _POOL.submit(lambda: _lightning_part(cfg, hub.lightning.get(hub.client, now), lat, lon, now)),
        "estaciones": _POOL.submit(lambda: _stations_part(cfg, hub.stations(now), lat, lon, now, hours)),
        "pronostico": _POOL.submit(lambda: _forecast_part(cfg, hub.forecast(lat, lon))),
    }
    parts: dict[str, dict] = {}
    sources: dict[str, dict] = {}
    for name, fut in futures.items():
        try:
            parts[name] = fut.result(timeout=120)
            sources[name] = {"ok": True, "summary": parts[name]["summary"]}
        except Exception as exc:  # noqa: BLE001 - one failing source must not blank the page
            log.warning("%s failed: %s", name, exc)
            sources[name] = {"ok": False, "error": _err(exc)}

    order = {AlertType.APPROACHING: 0, AlertType.NOW: 1, AlertType.RISK: 2}
    alerts = sorted(
        (p["eval"].alert for p in parts.values() if p.get("eval") and p["eval"].alert),
        key=lambda a: (-a.severity, order.get(a.key, 9)),
    )
    level = max((a.severity for a in alerts), default=None)
    st = parts.get("estaciones", {})
    return {
        "now": _ms(now),
        "location": {"lat": lat, "lon": lon},
        "rings_km": cfg.glm.rings_km,
        "alert_radius_km": cfg.glm.alert_radius_km,
        "emas_radius_km": cfg.emas.radius_km,
        "hours": hours,
        "thresholds": {
            "sustained_wind_kmh": cfg.emas.sustained_wind_kmh,
            "rain_rate_mm_h": cfg.emas.rain_rate_mm_h,
            "severe_rain_rate_mm_h": cfg.emas.severe_rain_rate_mm_h,
        },
        "level": Severity(level).label if level else None,
        "alerts": [a.to_json() for a in alerts],
        "sources": sources,
        "flashes": parts.get("rayos", {}).get("flashes", []),
        "stations": st.get("stations", []),
        "stations_note": st.get("note", ""),
        "series": st.get("series", {}),
        "history_backend": hub.history.name,
        "forecast": parts["pronostico"]["forecast"] if "pronostico" in parts else {"error": sources["pronostico"]["error"]},
    }
