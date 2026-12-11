"""Thresholds and source settings. Plain defaults; the point comes with each request."""

from __future__ import annotations

from dataclasses import dataclass, field

TIMEZONE = "America/Asuncion"

# Paraguay's bounding box (rounded outward). Points outside it are rejected: the stations,
# the lightning cache and the copy on the page are all Paraguay-specific.
PY_LAT_MIN, PY_LAT_MAX = -27.62, -19.28
PY_LON_MIN, PY_LON_MAX = -62.66, -54.24

# Map default before the visitor picks a point: Asunción city centre.
DEFAULT_LAT, DEFAULT_LON = -25.2637, -57.5759


def in_paraguay(lat: float, lon: float) -> bool:
    return PY_LAT_MIN <= lat <= PY_LAT_MAX and PY_LON_MIN <= lon <= PY_LON_MAX


@dataclass
class OpenMeteoConfig:
    url: str = "https://api.open-meteo.com/v1/forecast"
    forecast_hours: int = 24  # charts show a day; the RISK rule looks at the first risk_window_hours
    risk_window_hours: int = 6
    gust_kmh: float = 60.0
    cape_jkg: float = 1500.0
    thunder_code: int = 95  # WMO 95 = thunderstorm, 96/99 = with hail
    precip_mm_h: float = 20.0
    severe_gust_kmh: float = 90.0  # escalates RISK to severe
    cache_minutes: int = 10
    cell_deg: float = 0.05  # forecasts are cached per ~5 km cell


@dataclass
class GlmConfig:
    bucket_url: str = "https://noaa-goes19.s3.amazonaws.com"
    product: str = "GLM-L2-LCFA"
    keep_minutes: int = 30  # flashes kept (and drawn); the rule needs 2 × window_minutes
    window_minutes: int = 10
    rings_km: list[float] = field(default_factory=lambda: [20.0, 50.0, 100.0])
    min_flashes: int = 5  # in alert_radius_km, current window
    alert_radius_km: float = 50.0
    severe_radius_km: float = 20.0
    # Flashes within severe_radius_km that fire SEVERE even without a worsening trend
    # (storm parked overhead).
    overhead_min_flashes: int = 3
    approach_margin_km: float = 5.0  # nearest flash must be this much closer to count
    max_data_age_minutes: int = 10
    refresh_seconds: int = 60
    download_workers: int = 16
    # flash_quality_flag 1/3/5 = "degraded" because the flash was very large/long; those are
    # real flashes from intense storms, so they are kept.
    good_quality_only: bool = False
    # Region kept in memory: Paraguay plus a margin wider than the outer ring.
    pad_deg: float = 1.1


@dataclass
class EmasConfig:
    url: str = "https://www.meteorologia.gov.py/emas/data.json"
    radius_km: float = 25.0  # stations that feed the NOW rule
    show_nearest: int = 3  # shown (not evaluated) when none is within radius_km
    max_age_minutes: int = 45  # skip stations whose latest observation is older (feed lags 20–60 min)
    retention_hours: int = 48
    refresh_seconds: int = 120
    # Gust-front signature: temperature drop together with a pressure jump or a wind spike.
    gust_front_window_minutes: int = 15
    temp_drop_c: float = 4.0
    qnh_jump_hpa: float = 1.5
    wind_spike_rise_kmh: float = 20.0  # wind increase within the window...
    wind_spike_min_kmh: float = 30.0  # ...reaching at least this
    # Sustained wind (the feed has no gust field).
    sustained_wind_kmh: float = 50.0
    severe_wind_kmh: float = 70.0
    # Rain rate = max(10-min amount × 6, last-60-min total).
    rain_rate_mm_h: float = 20.0
    severe_rain_rate_mm_h: float = 40.0  # raudales risk
    # Raise severity one level when this many stations trigger within the window.
    multi_station_count: int = 2
    multi_station_window_minutes: int = 15


@dataclass
class Config:
    openmeteo: OpenMeteoConfig = field(default_factory=OpenMeteoConfig)
    glm: GlmConfig = field(default_factory=GlmConfig)
    emas: EmasConfig = field(default_factory=EmasConfig)
    http_timeout_s: float = 20.0
    http_connect_timeout_s: float = 5.0
