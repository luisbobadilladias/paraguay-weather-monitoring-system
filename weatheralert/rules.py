"""Pure rule functions: source reading + config -> Evaluation (active flag + optional Alert)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from weatheralert.config import TIMEZONE, Config
from weatheralert.geo import compass_es
from weatheralert.models import Alert, AlertType, Evaluation, Observation, Severity, StationMeta
from weatheralert.sources.glm import WindowStats
from weatheralert.sources.openmeteo import ForecastHour, ForecastReading

HAIL_CODES = {96, 99}
TZ = ZoneInfo(TIMEZONE)


# --------------------------------------------------------------------------- RISK (forecast)


def _hour_reasons(h: ForecastHour, cfg: Config) -> list[str]:
    om = cfg.openmeteo
    reasons = []
    if h.gust_kmh is not None and h.gust_kmh >= om.gust_kmh:
        reasons.append("gust")
    if (
        h.cape is not None
        and h.weather_code is not None
        and h.cape >= om.cape_jkg
        and h.weather_code >= om.thunder_code
    ):
        reasons.append("convective")
    if h.precip_mm is not None and h.precip_mm >= om.precip_mm_h:
        reasons.append("precip")
    return reasons


def evaluate_forecast(reading: ForecastReading, cfg: Config) -> Evaluation:
    om = cfg.openmeteo
    window = reading.hours[: om.risk_window_hours]
    hits = [(h, r) for h in window if (r := _hour_reasons(h, cfg))]
    if not hits:
        return Evaluation(key=AlertType.RISK, active=False)

    hours = [h for h, _ in hits]
    max_gust = max((h.gust_kmh or 0) for h in hours)
    max_cape = max((h.cape or 0) for h in hours)
    max_precip = max((h.precip_mm or 0) for h in hours)
    hail = any(h.weather_code in HAIL_CODES for h in hours)
    severe = hail or max_gust >= om.severe_gust_kmh

    first, last = hours[0].time, hours[-1].time
    span = f"A las {first:%H}h" if first == last else f"Entre {first:%H} y {last:%H}h"
    details = []
    if any("convective" in r for _, r in hits):
        details.append(f"CAPE {max_cape:.0f} J/kg con tormenta prevista")
    if hail:
        details.append("posible granizo")
    if max_gust >= om.gust_kmh or severe:
        details.append(f"ráfagas {max_gust:.0f} km/h")
    if max_precip >= om.precip_mm_h:
        details.append(f"lluvia {max_precip:.0f} mm/h")

    return Evaluation(
        key=AlertType.RISK,
        active=True,
        alert=Alert(
            key=AlertType.RISK,
            severity=Severity.SEVERE if severe else Severity.WARNING,
            title="🌩️ Riesgo de tormenta",
            message=f"{span}: " + ", ".join(details),
            data={"hours": [h.time.isoformat() for h in hours]},
        ),
    )


# --------------------------------------------------------------------------- APPROACHING (GLM)


def glm_trend(cur: WindowStats, prev: WindowStats, cfg: Config) -> tuple[bool, bool]:
    """(count_rising, getting_closer) for the alert ring, current vs previous window."""
    g = cfg.glm
    rising = cur.count(g.alert_radius_km) > prev.count(g.alert_radius_km)
    closer = (
        cur.nearest_km is not None
        and prev.nearest_km is not None
        and cur.nearest_km < prev.nearest_km - g.approach_margin_km
    )
    return rising, closer


def evaluate_glm(cur: WindowStats, prev: WindowStats, cfg: Config) -> Evaluation:
    g = cfg.glm
    n_alert = cur.count(g.alert_radius_km)
    n_severe = cur.count(g.severe_radius_km)
    n_outer = cur.count(max(g.rings_km))
    rising, closer = glm_trend(cur, prev, cfg)
    active = n_alert >= g.min_flashes or n_severe >= 1

    severity: Severity | None = None
    if n_alert >= g.min_flashes and (rising or closer):
        severity = Severity.SEVERE if n_severe >= 1 else Severity.WARNING
    if n_severe >= g.overhead_min_flashes:  # parked overhead: severe even without a trend
        severity = Severity.SEVERE
    if severity is None:
        return Evaluation(key=AlertType.APPROACHING, active=active)

    dist = cur.nearest_km or 0.0
    direction = compass_es(cur.nearest_bearing or 0.0)
    if dist <= g.severe_radius_km:
        head = f"⚡ Rayos a {dist:.0f} km ({direction})"
        head += ", acercándose" if closer else ", tormenta sobre la zona"
    else:
        head = f"⚡ Tormenta a {dist:.0f} km al {direction}"
        if closer:
            head += ", acercándose"
        elif rising:
            head += ", intensificándose"
    message = f"{head} — {n_outer} rayos en {g.window_minutes} min (≤{max(g.rings_km):g} km)"
    return Evaluation(
        key=AlertType.APPROACHING,
        active=True,
        alert=Alert(
            key=AlertType.APPROACHING,
            severity=severity,
            title="⚡ Tormenta eléctrica cerca" if severity < Severity.SEVERE else "⚡ Rayos muy cerca",
            message=message,
            data={
                "nearest_km": cur.nearest_km,
                "prev_nearest_km": prev.nearest_km,
                "rising": rising,
                "closer": closer,
            },
        ),
    )


# --------------------------------------------------------------------------- NOW (DMH EMAs)


@dataclass(frozen=True)
class StationEvent:
    station: StationMeta
    obs_time: datetime
    kind: str  # "gust_front" | "wind" | "rain"
    severity: Severity
    text: str


def station_events(
    meta: StationMeta, series: Sequence[Observation], cfg: Config, since: datetime
) -> list[StationEvent]:
    """Evaluate every observation at/after `since` against the station's own recent history."""
    e = cfg.emas
    events: list[StationEvent] = []
    for i, o in enumerate(series):
        if o.obs_time < since:
            continue

        def ev(kind: str, sev: Severity, text: str) -> None:
            events.append(StationEvent(meta, o.obs_time, kind, sev, text))

        # Gust front: sharp cooling plus a pressure jump or a wind spike, within the window.
        start = o.obs_time - timedelta(minutes=e.gust_front_window_minutes)
        prev = [p for p in series[:i] if p.obs_time >= start]
        warm = [p for p in prev if p.temp_c is not None]
        if o.temp_c is not None and warm:
            peak = max(warm, key=lambda p: p.temp_c)  # type: ignore[arg-type,return-value]
            drop = peak.temp_c - o.temp_c  # type: ignore[operator]
            if drop >= e.temp_drop_c:
                qnhs = [p.qnh_hpa for p in prev if p.qnh_hpa is not None]
                jump = o.qnh_hpa - min(qnhs) if o.qnh_hpa is not None and qnhs else None
                winds = [p.wind_kmh for p in prev if p.wind_kmh is not None]
                calm = min(winds) if winds else None
                pressure_hit = jump is not None and jump >= e.qnh_jump_hpa
                wind_hit = (
                    calm is not None
                    and o.wind_kmh is not None
                    and o.wind_kmh >= e.wind_spike_min_kmh
                    and o.wind_kmh - calm >= e.wind_spike_rise_kmh
                )
                if pressure_hit or wind_hit:
                    parts = [f"−{drop:.1f} °C"]
                    if pressure_hit:
                        parts.append(f"+{jump:.1f} hPa")
                    if wind_hit:
                        parts.append(f"viento {calm:.0f}→{o.wind_kmh:.0f} km/h")
                    mins = (o.obs_time - peak.obs_time).total_seconds() / 60
                    ev("gust_front", Severity.WARNING, f"frente de ráfagas ({', '.join(parts)} en {mins:.0f} min)")

        # Sustained wind (no gust field in this feed).
        if o.wind_kmh is not None and o.wind_kmh >= e.sustained_wind_kmh:
            sev = Severity.SEVERE if o.wind_kmh >= e.severe_wind_kmh else Severity.WARNING
            ev("wind", sev, f"viento sostenido {o.wind_kmh:.0f} km/h")

        # Rain rate from 10-min amounts: max(last 10 min × 6, total of the last 60 min).
        if o.precip_mm is not None:
            hour_start = o.obs_time - timedelta(minutes=60)
            mm60 = sum(p.precip_mm for p in series[: i + 1] if p.obs_time > hour_start and p.precip_mm is not None)
            rate10 = o.precip_mm * 6
            rate = max(rate10, mm60)
            if rate >= e.rain_rate_mm_h:
                sev = Severity.SEVERE if rate >= e.severe_rain_rate_mm_h else Severity.WARNING
                label = "lluvia torrencial, riesgo de raudales" if sev == Severity.SEVERE else "lluvia intensa"
                ev("rain", sev, f"{label} ({o.precip_mm:.1f} mm en 10 min ≈ {rate10:.0f} mm/h; {mm60:.0f} mm en 1 h)")
    return events


def max_stations_within(events: Sequence[StationEvent], window: timedelta) -> int:
    """Largest number of distinct stations with events inside any window of this length."""
    best = 0
    for anchor in events:
        codes = {
            x.station.code for x in events if anchor.obs_time <= x.obs_time <= anchor.obs_time + window
        }
        best = max(best, len(codes))
    return best


def evaluate_emas(
    stations: Sequence[StationMeta], series: dict[str, list[Observation]], cfg: Config, now: datetime
) -> Evaluation:
    """`stations`: the fresh stations within the radius of the point, with dist_km set."""
    e = cfg.emas
    since = now - timedelta(minutes=e.max_age_minutes)
    events: list[StationEvent] = []
    for st in stations:
        events += station_events(st, series.get(st.code, []), cfg, since)
    if not events:
        return Evaluation(key=AlertType.NOW, active=False)

    severity = max(x.severity for x in events)
    n_stations = max_stations_within(events, timedelta(minutes=e.multi_station_window_minutes))
    multi = n_stations >= e.multi_station_count
    if multi:
        severity = Severity(min(Severity.SEVERE, severity + 1))

    # One clause per station: its worst observation (latest on ties), all signals at that time.
    clauses = []
    by_station: dict[str, list[StationEvent]] = {}
    for x in events:
        by_station.setdefault(x.station.code, []).append(x)
    ranked = sorted(
        by_station.values(),
        key=lambda xs: (-max(x.severity for x in xs), xs[0].station.dist_km),
    )
    for xs in ranked:
        worst = max(xs, key=lambda x: (x.severity, x.obs_time))
        same_time = [x.text for x in xs if x.obs_time == worst.obs_time]
        st = worst.station
        clauses.append(f"{st.short_name} ({st.dist_km:.0f} km) {worst.obs_time.astimezone(TZ):%H:%M}: " + "; ".join(same_time))
    prefix = f"{n_stations} estaciones a la vez — " if multi else ""
    return Evaluation(
        key=AlertType.NOW,
        active=True,
        alert=Alert(
            key=AlertType.NOW,
            severity=severity,
            title="⛈️ Tiempo severo ahora",
            message="EMAs DMH: " + prefix + " · ".join(clauses),
            data={"multi_station": n_stations},
        ),
    )
