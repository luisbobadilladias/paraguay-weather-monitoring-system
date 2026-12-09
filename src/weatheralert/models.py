"""Shared domain types."""

from __future__ import annotations

from dataclasses import dataclass, field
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
    NOW = "NOW"  # METAR observations
    OFFICIAL = "OFFICIAL"  # DMH bulletins
    SOURCE_DOWN = "SOURCE_DOWN"

    # Types that emit an "all clear" once the condition is gone.
    WITH_ALL_CLEAR = frozenset({APPROACHING, NOW})


@dataclass
class Alert:
    key: str  # dedupe key, e.g. "APPROACHING" or "SOURCE_DOWN:glm"
    severity: Severity
    title: str
    message: str
    # When set, the alert is re-sent only when this id changes (no time cooldown).
    dedupe_id: str | None = None
    # Set on "all clear" alerts: the key whose active episode this closes.
    clears: str | None = None
    low_priority: bool = False
    data: dict[str, Any] = field(default_factory=dict)


@dataclass
class Evaluation:
    """Result of applying one rule to one source reading."""

    key: str
    active: bool  # condition currently present (drives "all clear")
    alert: Alert | None = None
