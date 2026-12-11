"""A storm cell tracks from 120 km W straight over the point; the lightning rule is evaluated every 5 min."""

from __future__ import annotations

import re
from datetime import datetime, timedelta

from weatheralert import rules
from weatheralert.config import Config
from weatheralert.models import Alert, Severity
from weatheralert.sources.glm import window_stats

from conftest import storm_cell_flashes


def timeline(cfg: Config, flashes, start: datetime, minutes: int, step: int = 5) -> list[tuple[datetime, Alert | None]]:
    """What the page would show at each refresh."""
    g = cfg.glm
    out = []
    t = start
    while t <= start + timedelta(minutes=minutes):
        cur = window_stats(flashes, t, g.window_minutes, g.rings_km)
        prev = window_stats(flashes, t - timedelta(minutes=g.window_minutes), g.window_minutes, g.rings_km)
        out.append((t, rules.evaluate_glm(cur, prev, cfg).alert))
        t += timedelta(minutes=step)
    return out


def test_storm_cell_moving_toward_point(cfg: Config, t0: datetime) -> None:
    tl = timeline(cfg, storm_cell_flashes(t0), t0, minutes=320)
    shown = [(t, a) for t, a in tl if a]
    log = [f"{t:%H:%M} {a.severity.label} {a.message}" for t, a in shown]

    (t_warn, warn) = shown[0]
    assert warn.severity == Severity.WARNING, log  # first: storm enters the 50 km ring
    assert 20 < warn.data["nearest_km"] <= 50
    assert re.fullmatch(
        r"⚡ Tormenta a \d+ km al O, (acercándose|intensificándose) — \d+ rayos en 10 min \(≤100 km\)",
        warn.message,
    ), warn.message
    t_sev, severe = next((t, a) for t, a in shown if a.severity == Severity.SEVERE)
    assert severe.data["nearest_km"] <= 20
    assert t_sev - t_warn < timedelta(minutes=60)  # lead time, then escalation
    # Cell dies at ~t0+213 min: nothing is shown after the last flashes leave the windows.
    assert all(a is None for t, a in tl if t > t0 + timedelta(minutes=213 + 20)), log


def test_far_storm_does_not_alert(cfg: Config, t0: datetime) -> None:
    # A storm that stays 80+ km away (never enters the 50 km ring).
    flashes = [f for f in storm_cell_flashes(t0) if f[1] > 80]
    assert all(a is None for _, a in timeline(cfg, flashes, t0, minutes=320))


def test_receding_storm_never_reports_approaching(cfg: Config, t0: datetime) -> None:
    # Western half of the track, time-reversed: a cell that pops up ~30 km W and moves away.
    flashes = [f for f in storm_cell_flashes(t0) if f[1] > 30 and 200 < f[2] < 340]
    t_lo, t_hi = min(f[0] for f in flashes), max(f[0] for f in flashes)
    receding = [(t_lo + (t_hi - f[0]), f[1], f[2]) for f in flashes]
    alerts = [a for _, a in timeline(cfg, receding, t0, minutes=320) if a]
    assert all(a.severity == Severity.WARNING for a in alerts)
    assert not any("acercándose" in a.message for a in alerts)
