"""Open-Meteo forecast API (free for non-commercial use, no key, CC BY 4.0). https://open-meteo.com/en/docs"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx

from weatheralert.config import TIMEZONE, OpenMeteoConfig
from weatheralert.sources import http_get

HOURLY_VARS = ["cape", "lifted_index", "wind_gusts_10m", "precipitation", "weather_code"]


@dataclass(frozen=True)
class ForecastHour:
    time: datetime  # local, tz-aware
    cape: float | None
    lifted_index: float | None
    gust_kmh: float | None
    precip_mm: float | None
    weather_code: int | None


@dataclass
class ForecastReading:
    hours: list[ForecastHour]

    def summary(self) -> str:
        if not self.hours:
            return "sin datos horarios"
        mx = lambda vals: max((v for v in vals if v is not None), default=None)  # noqa: E731
        return (
            f"{len(self.hours)} h desde las {self.hours[0].time:%H:%M}: "
            f"CAPE máx {mx(h.cape for h in self.hours)} J/kg, "
            f"ráfaga máx {mx(h.gust_kmh for h in self.hours)} km/h, "
            f"lluvia máx {mx(h.precip_mm for h in self.hours)} mm/h"
        )


def parse(payload: dict, tz: ZoneInfo) -> ForecastReading:
    hourly = payload["hourly"]
    times = hourly["time"]

    def col(name: str) -> list:
        values = hourly.get(name)
        return values if values is not None else [None] * len(times)

    hours = [
        ForecastHour(
            time=datetime.fromisoformat(t).replace(tzinfo=tz),
            cape=cape,
            lifted_index=li,
            gust_kmh=gust,
            precip_mm=precip,
            weather_code=int(code) if code is not None else None,
        )
        for t, cape, li, gust, precip, code in zip(
            times,
            col("cape"),
            col("lifted_index"),
            col("wind_gusts_10m"),
            col("precipitation"),
            col("weather_code"),
            strict=True,
        )
    ]
    return ForecastReading(hours=hours)


def fetch(om: OpenMeteoConfig, client: httpx.Client, lat: float, lon: float) -> ForecastReading:
    params = {
        "latitude": round(lat, 4),
        "longitude": round(lon, 4),
        "hourly": ",".join(HOURLY_VARS),
        "timezone": TIMEZONE,
        "forecast_hours": om.forecast_hours,  # starts at the current hour
        "wind_speed_unit": "kmh",
        "precipitation_unit": "mm",
    }
    resp = http_get(client, om.url, params=params)
    return parse(resp.json(), ZoneInfo(TIMEZONE))
