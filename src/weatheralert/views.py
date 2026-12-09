"""Read-only views over state.json + the SQLite series, shared by `status` and the menu bar."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from weatheralert.config import Config
from weatheralert.obsdb import ObsDB
from weatheralert.state import State

ICONS = {None: "🌤", "info": "ℹ️", "warning": "⚡", "severe": "⛈️"}
SEVERITY_ES = {"info": "info", "warning": "aviso", "severe": "severo"}
STALE_RUN_MINUTES = 15  # three missed 5-min runs


def _fmt(v: float | None, unit: str, digits: int = 1) -> str:
    return "S/D" if v is None else f"{v:.{digits}f}{unit}"


def ago_es(minutes: float) -> str:
    if minutes < 1:
        return "recién"
    if minutes < 120:
        return f"hace {minutes:.0f} min"
    if minutes < 48 * 60:
        return f"hace {minutes / 60:.1f} h"
    return f"hace {minutes / 1440:.0f} días"


@dataclass
class StationRow:
    name: str
    dist_km: float
    obs_time: datetime | None
    age_min: float | None
    stale: bool
    text: str  # readings, or why there are none


def station_rows(cfg: Config, now: datetime) -> list[StationRow]:
    """Latest stored observation for every EMA within the radius, nearest first."""
    path = cfg.obs_db_path
    if not cfg.emas.enabled or not path.exists():
        return []
    db = ObsDB.scratch_copy(path)  # never hold a lock on the live DB
    try:
        stations = [s for s in db.stations() if s.dist_km <= cfg.emas.radius_km]
        series = db.series([s.code for s in stations], now - timedelta(hours=cfg.emas.retention_hours))
    finally:
        db.close()
    rows = []
    for st in stations:
        obs = series.get(st.code, [])
        if not obs:
            rows.append(StationRow(st.short_name, st.dist_km, None, None, True, "sin datos en 48 h"))
            continue
        o = obs[-1]
        age = (now - o.obs_time).total_seconds() / 60
        hour = sum(p.precip_mm or 0 for p in obs if p.obs_time > o.obs_time - timedelta(minutes=60))
        text = (
            f"{_fmt(o.temp_c, '°C')}  {_fmt(o.rh_pct, '%', 0)}  QNH {_fmt(o.qnh_hpa, '')}  "
            f"viento {_fmt(o.wind_kmh, ' km/h', 0)}  lluvia {_fmt(o.precip_mm, ' mm')}/10min, {hour:.1f} mm/1h"
        )
        rows.append(StationRow(st.short_name, st.dist_km, o.obs_time, age, age > cfg.emas.max_age_minutes, text))
    return rows


@dataclass
class MenuView:
    icon: str
    title: str  # menu-bar text: icon, plus "!" when something is wrong
    header: str
    alerts: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)
    stations: list[str] = field(default_factory=list)
    recent: list[str] = field(default_factory=list)


def build_menu_view(cfg: Config, state: State, now: datetime, stations: list[StationRow]) -> MenuView:
    tz = ZoneInfo(cfg.location.timezone)
    lr = state.last_run
    if not lr:
        return MenuView("💤", "💤", "Sin ejecuciones todavía", problems=["Ejecutá `weatheralert install`"])

    at = datetime.fromisoformat(lr["at"])
    age = (now - at).total_seconds() / 60
    level = lr.get("level")
    icon = ICONS.get(level, "🌤")
    view = MenuView(icon, icon, f"Última verificación {at.astimezone(tz):%H:%M} ({ago_es(age)})")

    for a in lr.get("current_alerts", []):
        view.alerts.append(f"[{SEVERITY_ES.get(a['severity'], a['severity'])}] {a['title']} — {a['message']}")
    if not view.alerts:
        view.alerts.append("Sin alertas activas")

    if age > STALE_RUN_MINUTES:
        view.icon = view.title = "💤"
        view.problems.append(f"El agente no corre desde {ago_es(age)} (¿launchd cargado? ¿Mac dormida?)")
    for name, s in lr.get("sources", {}).items():
        health = state.sources.get(name)
        if s["ok"]:
            view.sources.append(f"✓ {name}: {s['summary']}")
        else:
            streak = health.consecutive_failures if health else 1
            view.sources.append(f"✗ {name}: {s['error']}")
            view.problems.append(f"{name} con error ({streak} seguidas)")
    if any(not s["ok"] for s in lr.get("sources", {}).values()) and view.title != "💤":
        view.title = f"{view.icon}!"

    for r in stations:
        when = f"{r.obs_time.astimezone(tz):%H:%M}" if r.obs_time else "--:--"
        flag = " (desactualizada)" if r.stale and r.obs_time else ""
        view.stations.append(f"{r.name} · {r.dist_km:.0f} km · {when}{flag}: {r.text}")

    for h in reversed(state.history[-10:]):
        t = datetime.fromisoformat(h["at"]).astimezone(tz)
        note = " (silenciada)" if h.get("suppressed") else ("" if h.get("via") else " (no entregada)")
        view.recent.append(f"{t:%d/%m %H:%M} {h['title']} — {h['message']}{note}")
    return view


def load_view(cfg: Config, now: datetime | None = None) -> MenuView:
    now = now or datetime.now(UTC)
    return build_menu_view(cfg, State.load(cfg.state_path), now, station_rows(cfg, now))
