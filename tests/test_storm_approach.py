"""End-to-end rule + dispatch test: a storm cell tracks from 120 km W straight over Asunción."""

from __future__ import annotations

import re
from datetime import datetime, timedelta

from weatheralert import dispatch, rules
from weatheralert.config import Config
from weatheralert.models import Alert, AlertType, Severity
from weatheralert.sources.glm import window_stats
from weatheralert.state import State

from conftest import storm_cell_flashes


def simulate(cfg: Config, flashes, start: datetime, minutes: int, step: int = 5):
    """Run the GLM rule every `step` minutes like launchd would; return the sent alerts."""
    state = State()
    sent: list[tuple[datetime, Alert]] = []
    g = cfg.glm
    t = start
    while t <= start + timedelta(minutes=minutes):
        cur = window_stats(flashes, t, g.window_minutes, g.rings_km)
        prev = window_stats(flashes, t - timedelta(minutes=g.window_minutes), g.window_minutes, g.rings_km)
        ev = rules.evaluate_glm(cur, prev, cfg)
        plan = dispatch.plan([ev], [], set(), state, t, cfg)
        for a in plan.send:
            dispatch.mark_sent(a, state, t)
            sent.append((t, a))
        t += timedelta(minutes=step)
    return sent


def test_storm_cell_moving_toward_asuncion(cfg: Config, t0: datetime) -> None:
    flashes = storm_cell_flashes(t0)
    sent = simulate(cfg, flashes, t0, minutes=320)

    log = [f"{t:%H:%M} {a.severity.label} {a.message}" for t, a in sent]
    kinds = [(a.key, a.severity) for _, a in sent]
    # warning (enters 50 km ring) -> severe (flash <= 20 km, bypasses cooldown)
    # -> severe reminders no more than hourly while overhead -> one all-clear.
    assert kinds[0] == (AlertType.APPROACHING, Severity.WARNING), log
    assert kinds[1] == (AlertType.APPROACHING, Severity.SEVERE), log
    assert kinds[-1] == (f"{AlertType.APPROACHING}:CLEAR", Severity.INFO), log
    assert all(k == (AlertType.APPROACHING, Severity.SEVERE) for k in kinds[2:-1]), log

    (t_warn, warn), (t_sev, severe), (t_clear, clear) = sent[0], sent[1], sent[-1]
    severe_times = [t for t, a in sent if a.severity == Severity.SEVERE]
    assert all(b - a >= timedelta(minutes=60) for a, b in zip(severe_times, severe_times[1:])), log
    # Warning arrives while the storm is still well outside Asunción (lead time).
    assert 20 < warn.data["nearest_km"] <= 50
    assert re.fullmatch(
        r"⚡ Tormenta a \d+ km al O, (acercándose|intensificándose) — \d+ rayos en 10 min \(≤100 km\)",
        warn.message,
    ), warn.message
    assert severe.data["nearest_km"] <= 20
    assert t_sev - t_warn < timedelta(minutes=60)  # escalation bypassed the cooldown
    # Cell dies at ~t0+213 min; all-clear needs the 50 km ring quiet for 30 min.
    assert t_clear >= t0 + timedelta(minutes=213 + 30)
    assert clear.clears == AlertType.APPROACHING


def test_far_storm_does_not_alert(cfg: Config, t0: datetime) -> None:
    # A storm that stays 80+ km away (passes north, never enters the 50 km ring).
    flashes = [f for f in storm_cell_flashes(t0) if f[1] > 80]
    assert simulate(cfg, flashes, t0, minutes=320) == []


def test_receding_storm_never_reports_approaching(cfg: Config, t0: datetime) -> None:
    # Western half of the track, time-reversed: a cell that pops up ~30 km W and moves away.
    flashes = [f for f in storm_cell_flashes(t0) if f[1] > 30 and 200 < f[2] < 340]
    t_lo, t_hi = min(f[0] for f in flashes), max(f[0] for f in flashes)
    receding = [(t_lo + (t_hi - f[0]), f[1], f[2]) for f in flashes]
    sent = simulate(cfg, receding, t0, minutes=320)
    alerts = [a for _, a in sent if a.clears is None]
    # At most the initial "new activity" warning; never severe, never "approaching".
    assert len(alerts) <= 1
    assert all(a.severity == Severity.WARNING for a in alerts)
    assert not any("acercándose" in a.message for a in alerts)
