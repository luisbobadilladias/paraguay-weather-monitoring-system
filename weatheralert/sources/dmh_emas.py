"""DMH Paraguay automatic weather stations (EMAs): https://www.meteorologia.gov.py/emas/data.json

Facts checked against the live feed (Dec 2026); they differ from what one might assume:
- The feed lists ~99 stations nationwide (Dec 2026); tests use a trimmed 9-station copy.
- `tiene_datos` is the string "si"/"no", not a boolean; `ultima_observacion` is null when "no".
- Observations are on a 10-min UTC grid, but arrive with a delay (often 20–40 min) and the
  feed only carries the *latest* one per station, so history has to be kept by us
  (see weatheralert.history) and a late batch can skip intermediate obs.
- `velocidad_viento` is in m/s (converted to km/h here); `valor` may be the string "Calmo".
- `presion_qfe` / `presion_qnh` have an empty unit; values are hPa.
- `precipitacion` (mm) is the amount in the 10-min interval ending at the observation time,
  not a running total.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import httpx

from weatheralert.config import EmasConfig
from weatheralert.models import Observation, StationMeta
from weatheralert.sources import http_get

log = logging.getLogger(__name__)

_SPEED_TO_KMH = {"m/s": 3.6, "km/h": 1.0, "kmh": 1.0, "kt": 1.852, "kn": 1.852}
_HAS_DATA = {"si", "sí", "true", "1", "yes"}


@dataclass
class FeedStation:
    meta: StationMeta
    latest: Observation | None
    note: str = ""  # why there is no observation


@dataclass
class Feed:
    updated: datetime | None
    stations: list[FeedStation]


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


def parse_payload(payload: dict[str, Any]) -> Feed:
    updated = None
    if isinstance(payload.get("actualizado"), dict) and payload["actualizado"].get("utc"):
        updated = datetime.fromisoformat(payload["actualizado"]["utc"])
    out: list[FeedStation] = []
    for key, st in (payload.get("estaciones") or {}).items():
        md = st.get("metadatos") or {}
        try:
            lat, lon = float(md["latitud"]), float(md["longitud"])
        except (KeyError, TypeError, ValueError):
            continue
        meta = StationMeta(
            code=str(md.get("codigo") or key),
            name=str(md.get("nombre") or key),
            city=str(md.get("ciudad") or ""),
            department=str(md.get("departamento") or ""),
            lat=lat,
            lon=lon,
        )
        has_data = str(st.get("tiene_datos", "")).strip().lower() in _HAS_DATA
        raw_obs = st.get("ultima_observacion")
        if not has_data or not isinstance(raw_obs, dict):
            out.append(FeedStation(meta, None, "sin datos"))
            continue
        try:
            out.append(FeedStation(meta, parse_observation(meta.code, raw_obs)))
        except (KeyError, TypeError, ValueError) as exc:
            out.append(FeedStation(meta, None, f"observación ilegible: {exc}"))
    return Feed(updated, out)


def fetch(e: EmasConfig, client: httpx.Client) -> Feed:
    return parse_payload(http_get(client, e.url).json())
