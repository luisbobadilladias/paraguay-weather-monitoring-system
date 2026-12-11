"""Shared domain types."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import IntEnum
from typing import Any


class Severity(IntEnum):
    INFO = 1
    WARNING = 2
    SEVERE = 3

    @property
    def label(self) -> str:
        return self.name.lower()


class AlertType:
    RISK = "RISK"  # forecast, hours ahead
    APPROACHING = "APPROACHING"  # GLM lightning, 0–60 min
    NOW = "NOW"  # DMH station observations


@dataclass
class Alert:
    key: str
    severity: Severity
    title: str
    message: str
    data: dict[str, Any] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        return {"key": self.key, "severity": self.severity.label, "title": self.title, "message": self.message}


@dataclass
class Evaluation:
    """Result of applying one rule to one source reading."""

    key: str
    active: bool  # condition currently present
    alert: Alert | None = None


@dataclass(frozen=True)
class Observation:
    station: str
    obs_time: datetime  # UTC
    temp_c: float | None = None
    rh_pct: float | None = None
    qfe_hpa: float | None = None
    qnh_hpa: float | None = None
    precip_mm: float | None = None  # amount in the 10-min interval ending at obs_time
    wind_dir: float | None = None
    wind_kmh: float | None = None


@dataclass(frozen=True)
class StationMeta:
    code: str
    name: str
    city: str
    department: str
    lat: float
    lon: float
    dist_km: float = 0.0  # from the requested point; 0 until placed

    @property
    def short_name(self) -> str:
        name = self.name.split(" - ")[0].strip()
        return name if len(name) <= 32 else name[:31].rstrip() + "…"
