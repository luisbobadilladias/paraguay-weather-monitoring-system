"""DMH Paraguay automatic weather stations (EMAs): https://www.meteorologia.gov.py/emas/data.json

Facts checked against the live feed (Dec 2026); they differ from what one might assume:
- `tiene_datos` is the string "si"/"no", not a boolean; `ultima_observacion` is null when "no".
- Observations are on a 10-min UTC grid, but arrive with a delay (often 20–40 min) and the
  feed only carries the *latest* one per station, so a late batch can skip intermediate obs.
- `velocidad_viento` is in m/s (converted to km/h here); `valor` may be the string "Calmo".
- `presion_qfe` / `presion_qnh` have an empty unit; values are hPa.
- `precipitacion` (mm) is the amount in the 10-min interval ending at the observation time,
  not a running total. DMH's own daily totals (/precipitacion-automatica/data.php) are sums of
  these 10-min values, and successive fetches show it returning to 0 when rain stops.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import httpx

from weatheralert.config import Config
from weatheralert.geo import haversine_km
from weatheralert.obsdb import ObsDB, Observation, StationMeta
from weatheralert.sources import http_get

log = logging.getLogger(__name__)

_SPEED_TO_KMH = {"m/s": 3.6, "km/h": 1.0, "kmh": 1.0, "kt": 1.852, "kn": 1.852}
_HAS_DATA = {"si", "sí", "true", "1", "yes"}
FUTURE_TOLERANCE = timedelta(minutes=5)


@dataclass
class StationStatus:
    meta: StationMeta
    latest: Observation | None
    fresh: bool
    skip_reason: str = ""


@dataclass
class EmasReading:
    updated: datetime | None
    stations: list[StationStatus]  # every station within the radius, nearest first
    series: dict[str, list[Observation]] = field(default_factory=dict)  # recent history (fresh only)
    new_rows: int = 0

    @property
    def fresh(self) -> list[StationStatus]:
        return [s for s in self.stations if s.fresh]

    def summary(self) -> str:
        parts = []
        for s in self.fresh:
            o = s.latest
            assert o is not None
            parts.append(
                f"{s.meta.short_name} {s.meta.dist_km:.0f}km @{o.obs_time:%H:%M}Z: "
                f"{_fmt(o.temp_c, '°C')} {_fmt(o.qnh_hpa, 'hPa')} viento {_fmt(o.wind_kmh, 'km/h', 0)} "
                f"lluvia {_fmt(o.precip_mm, 'mm')}/10min"
            )
        skipped = len(self.stations) - len(self.fresh)
        return f"{len(self.fresh)} fresh, {skipped} stale/no data, {self.new_rows} new obs | " + " | ".join(parts)


def _fmt(v: float | None, unit: str, digits: int = 1) -> str:
    return "S/D" if v is None else f"{v:.{digits}f}{unit}"


# --------------------------------------------------------------------------- parsing


def _number(field_: dict[str, Any] | None) -> float | None:
    if not isinstance(field_, dict):
        return None
    v = field_.get("valor")
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        if v.strip().lower() == "calmo":
            return 0.0
        try:
            return float(v.replace(",", "."))
        except ValueError:
            return None
    return None


def _speed_kmh(field_: dict[str, Any] | None) -> float | None:
    v = _number(field_)
    if v is None or field_ is None:
        return None
    unit = str(field_.get("unidad_medida", "")).strip().lower()
    factor = _SPEED_TO_KMH.get(unit)
    if factor is None:
        log.warning("emas: unknown wind unit %r; ignoring value", unit)
        return None
    return v * factor


def _pressure_hpa(field_: dict[str, Any] | None) -> float | None:
    v = _number(field_)
    return v if v is not None and 500.0 <= v <= 1100.0 else None  # unit is blank; sanity-check


def parse_observation(code: str, obs: dict[str, Any]) -> Observation:
    when = datetime.fromisoformat(obs["fecha"]["utc"])  # e.g. 2026-12-09T11:40:00+0000
    return Observation(
        station=code,
        obs_time=when,
        temp_c=_number(obs.get("temperatura_aire")),
        rh_pct=_number(obs.get("humedad_relativa")),
        qfe_hpa=_pressure_hpa(obs.get("presion_qfe")),
        qnh_hpa=_pressure_hpa(obs.get("presion_qnh")),
        precip_mm=_number(obs.get("precipitacion")),
        wind_dir=_number(obs.get("direccion_viento")),
        wind_kmh=_speed_kmh(obs.get("velocidad_viento")),
    )


def parse_payload(payload: dict[str, Any], cfg: Config, now: datetime) -> tuple[datetime | None, list[StationStatus]]:
    e = cfg.emas
    updated = None
    if isinstance(payload.get("actualizado"), dict) and payload["actualizado"].get("utc"):
        updated = datetime.fromisoformat(payload["actualizado"]["utc"])
    out: list[StationStatus] = []
    for key, st in (payload.get("estaciones") or {}).items():
        md = st.get("metadatos") or {}
        try:
            lat, lon = float(md["latitud"]), float(md["longitud"])
        except (KeyError, TypeError, ValueError):
            continue
        dist = float(haversine_km(cfg.location.lat, cfg.location.lon, lat, lon))
        if dist > e.radius_km:
            continue
        meta = StationMeta(
            code=str(md.get("codigo") or key),
            name=str(md.get("nombre") or key),
            city=str(md.get("ciudad") or ""),
            department=str(md.get("departamento") or ""),
            lat=lat,
            lon=lon,
            dist_km=round(dist, 2),
        )
        has_data = str(st.get("tiene_datos", "")).strip().lower() in _HAS_DATA
        raw_obs = st.get("ultima_observacion")
        if not has_data or not isinstance(raw_obs, dict):
            out.append(StationStatus(meta, None, False, "tiene_datos=no"))
            continue
        try:
            obs = parse_observation(meta.code, raw_obs)
        except (KeyError, TypeError, ValueError) as exc:
            out.append(StationStatus(meta, None, False, f"unparseable observation: {exc}"))
            continue
        age = now - obs.obs_time
        if obs.obs_time > now + FUTURE_TOLERANCE:
            out.append(StationStatus(meta, obs, False, f"timestamp in the future: {obs.obs_time:%Y-%m-%d %H:%M}Z"))
        elif age > timedelta(minutes=e.max_age_minutes):
            out.append(StationStatus(meta, obs, False, f"stale: last obs {obs.obs_time:%Y-%m-%d %H:%M}Z ({_age(age)})"))
        else:
            out.append(StationStatus(meta, obs, True))
    out.sort(key=lambda s: s.meta.dist_km)
    return updated, out


def _age(delta: timedelta) -> str:
    mins = delta.total_seconds() / 60
    if mins < 120:
        return f"{mins:.0f} min old"
    if mins < 48 * 60:
        return f"{mins / 60:.1f} h old"
    return f"{mins / 1440:.0f} days old"


# --------------------------------------------------------------------------- fetch


def fetch(cfg: Config, client: httpx.Client, db: ObsDB, now: datetime) -> EmasReading:
    e = cfg.emas
    resp = http_get(client, e.url)
    updated, stations = parse_payload(resp.json(), cfg, now)

    # Store every observation inside the retention window (stale ones are still real data);
    # the primary key dedupes repeats. Future-dated (clock-skewed) observations are dropped.
    retention = timedelta(hours=e.retention_hours)
    db.upsert_stations([s.meta for s in stations], now)
    storable = [
        s.latest
        for s in stations
        if s.latest is not None and now - retention <= s.latest.obs_time <= now + FUTURE_TOLERANCE
    ]
    new_rows = db.insert_observations(storable, now)
    db.prune(now, retention)

    picked = [f"{s.meta.short_name} ({s.meta.code}, {s.meta.dist_km:.1f} km)" for s in stations if s.fresh]
    skipped = [f"{s.meta.short_name} ({s.meta.code}, {s.meta.dist_km:.1f} km): {s.skip_reason}" for s in stations if not s.fresh]
    log.info("emas: %d station(s) within %g km; using: %s", len(stations), e.radius_km, "; ".join(picked) or "none")
    if skipped:
        log.info("emas: skipped: %s", "; ".join(skipped))

    fresh_codes = [s.meta.code for s in stations if s.fresh]
    history_from = now - timedelta(minutes=e.history_minutes)
    reading = EmasReading(updated, stations, db.series(fresh_codes, history_from), new_rows)
    if not fresh_codes:
        freshest = max((s for s in stations if s.latest), key=lambda s: s.latest.obs_time, default=None)  # type: ignore[union-attr]
        hint = (
            f"; freshest is {freshest.meta.short_name} at {freshest.latest.obs_time:%H:%M}Z"  # type: ignore[union-attr]
            if freshest
            else ""
        )
        raise RuntimeError(
            f"no EMA within {e.radius_km:g} km has an observation newer than {e.max_age_minutes} min{hint}"
        )
    return reading
