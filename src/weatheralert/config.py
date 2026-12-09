"""Configuration: dataclasses with defaults, overridden by a TOML file."""

from __future__ import annotations

import dataclasses
import logging
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

APP_SUPPORT_DIR = Path.home() / "Library" / "Application Support" / "weatheralert"
LOG_DIR = Path.home() / "Library" / "Logs" / "weatheralert"
DEFAULT_CONFIG_PATH = APP_SUPPORT_DIR / "config.toml"
DEFAULT_STATE_PATH = APP_SUPPORT_DIR / "state.json"


@dataclass
class LocationConfig:
    name: str = "Asunción"
    lat: float = -25.2637
    lon: float = -57.5759
    timezone: str = "America/Asuncion"


@dataclass
class OpenMeteoConfig:
    enabled: bool = True
    url: str = "https://api.open-meteo.com/v1/forecast"
    forecast_hours: int = 12
    risk_window_hours: int = 6
    gust_kmh: float = 60.0
    cape_jkg: float = 1500.0
    thunder_code: int = 95  # WMO 95 = thunderstorm, 96/99 = with hail
    precip_mm_h: float = 20.0
    severe_gust_kmh: float = 90.0  # escalates RISK to severe


@dataclass
class GlmConfig:
    enabled: bool = True
    bucket: str = "noaa-goes19"
    product: str = "GLM-L2-LCFA"
    # On a cold start we need window_minutes * 2 of history to compare windows.
    lookback_minutes: int = 20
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
    download_workers: int = 8
    # flash_quality_flag 1/3/5 = "degraded" because the flash was very large/long; those are
    # real flashes from intense storms, so keep them by default (see README).
    good_quality_only: bool = False


@dataclass
class MetarConfig:
    enabled: bool = True
    station: str = "SGAS"
    url: str = "https://aviationweather.gov/api/data/metar"
    gust_kt: int = 40
    severe_gust_kt: int = 50
    max_age_minutes: int = 90


@dataclass
class DmhConfig:
    enabled: bool = False
    urls: list[str] = field(
        default_factory=lambda: [
            "https://www.meteorologia.gov.py/avisos/",
            "https://www.meteorologia.gov.py/boletin-especial/",
        ]
    )
    keywords: list[str] = field(
        default_factory=lambda: [
            "central",
            "asunción",
            "asuncion",
            "territorio nacional",
            "todo el país",
            "todo el pais",
        ]
    )


@dataclass
class EmasConfig:
    enabled: bool = True
    url: str = "https://www.meteorologia.gov.py/emas/data.json"
    radius_km: float = 25.0
    max_age_minutes: int = 45  # skip stations whose latest observation is older (feed lags 20–60 min)
    retention_hours: int = 48
    db_path: Path | None = None  # default: weatheralert.sqlite next to the state file
    history_minutes: int = 90  # how much stored history the rules look at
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
class AlertsConfig:
    cooldown_minutes: int = 60
    cooldown_overrides: dict[str, int] = field(default_factory=dict)  # e.g. {RISK = 180}
    all_clear_minutes: int = 30
    source_down_after: int = 3
    quiet_hours_enabled: bool = False
    quiet_start: str = "23:00"
    quiet_end: str = "07:00"

    def cooldown_for(self, key: str) -> int:
        return self.cooldown_overrides.get(key, self.cooldown_minutes)


@dataclass
class MacosConfig:
    enabled: bool = True
    sound: str = "Glass"
    # "auto": terminal-notifier if installed (falls back to osascript if it fails, e.g. not yet
    # allowed in System Settings > Notifications). "osascript": always osascript.
    method: str = "auto"


@dataclass
class NtfyConfig:
    server: str = "https://ntfy.sh"
    topic: str = ""  # empty = disabled
    token: str = ""  # optional access token for protected topics


@dataclass
class PushoverConfig:
    enabled: bool = False
    app_token: str = ""
    user_key: str = ""


@dataclass
class NotifyConfig:
    macos: MacosConfig = field(default_factory=MacosConfig)
    ntfy: NtfyConfig = field(default_factory=NtfyConfig)
    pushover: PushoverConfig = field(default_factory=PushoverConfig)


@dataclass
class Config:
    location: LocationConfig = field(default_factory=LocationConfig)
    openmeteo: OpenMeteoConfig = field(default_factory=OpenMeteoConfig)
    glm: GlmConfig = field(default_factory=GlmConfig)
    metar: MetarConfig = field(default_factory=MetarConfig)
    dmh: DmhConfig = field(default_factory=DmhConfig)
    emas: EmasConfig = field(default_factory=EmasConfig)
    alerts: AlertsConfig = field(default_factory=AlertsConfig)
    notify: NotifyConfig = field(default_factory=NotifyConfig)
    state_path: Path = DEFAULT_STATE_PATH
    http_timeout_s: float = 20.0  # read/write
    http_connect_timeout_s: float = 5.0
    # Sources run in parallel; any still running after this counts as failed for this run.
    run_deadline_s: float = 90.0
    source_path: Path | None = None  # where this config was loaded from

    @property
    def obs_db_path(self) -> Path:
        return self.emas.db_path or self.state_path.with_name("weatheralert.sqlite")


def _merge(obj: Any, data: dict[str, Any], where: str) -> None:
    known = {f.name: f for f in dataclasses.fields(obj)}
    for key, value in data.items():
        if key not in known:
            log.warning("config: unknown key %s.%s (ignored)", where, key)
            continue
        current = getattr(obj, key)
        if dataclasses.is_dataclass(current) and isinstance(value, dict):
            _merge(current, value, f"{where}.{key}")
        elif isinstance(current, Path):
            setattr(obj, key, Path(value).expanduser())
        else:
            setattr(obj, key, value)


def resolve_config_path(explicit: Path | None) -> Path | None:
    """--config > $WEATHERALERT_CONFIG > ~/Library/Application Support/weatheralert/config.toml."""
    if explicit is not None:
        return explicit.expanduser()
    env = os.environ.get("WEATHERALERT_CONFIG")
    if env:
        return Path(env).expanduser()
    if DEFAULT_CONFIG_PATH.exists():
        return DEFAULT_CONFIG_PATH
    return None


def load_config(path: Path | None = None) -> Config:
    cfg = Config()
    resolved = resolve_config_path(path)
    if resolved is None:
        log.info("no config file found; using built-in defaults")
        return cfg
    with resolved.open("rb") as fh:
        data = tomllib.load(fh)
    _merge(cfg, data, "config")
    # Optional paths default to None, so _merge can't infer their type.
    db_path: Any = cfg.emas.db_path
    cfg.emas.db_path = Path(db_path).expanduser() if db_path else None
    cfg.source_path = resolved
    return cfg
