"""Pure rule functions: source reading + config -> Evaluation (active flag + optional Alert)."""

from __future__ import annotations

from weatheralert.config import Config
from weatheralert.geo import compass_es
from weatheralert.models import Alert, AlertType, Evaluation, Severity
from weatheralert.sources.dmh import DmhReading
from weatheralert.sources.glm import GlmReading, WindowStats
from weatheralert.sources.metar import KT_TO_KMH, MetarReading
from weatheralert.sources.openmeteo import ForecastHour, ForecastReading

HAIL_CODES = {96, 99}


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
            title="🌩️ Riesgo de tormenta hoy",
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
    # "Active" = storm still in the alert ring, regardless of trend (drives all-clear).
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
                "counts": {f"{k:g}": v for k, v in cur.counts.items()},
                "prev_counts": {f"{k:g}": v for k, v in prev.counts.items()},
                "nearest_km": cur.nearest_km,
                "prev_nearest_km": prev.nearest_km,
                "rising": rising,
                "closer": closer,
            },
        ),
    )


def evaluate_glm_reading(reading: GlmReading, cfg: Config) -> Evaluation:
    if reading.stale:
        return Evaluation(key=AlertType.APPROACHING, active=False)
    return evaluate_glm(reading.current, reading.previous, cfg)


# --------------------------------------------------------------------------- NOW (METAR)

_FLAG_ES = {
    "TS": "tormenta eléctrica",
    "VCTS": "tormenta en las cercanías",
    "+RA": "lluvia fuerte",
    "GR": "granizo",
    "GS": "granizo pequeño",
    "SQ": "turbonada",
}


def evaluate_metar(reading: MetarReading, cfg: Config) -> Evaluation:
    flags = reading.flags
    if not flags:
        return Evaluation(key=AlertType.NOW, active=False)

    gust = reading.gust_kt or 0
    if "GR" in flags or "SQ" in flags or gust >= cfg.metar.severe_gust_kt:
        severity = Severity.SEVERE
    elif any(f in flags for f in ("TS", "+RA", "GS", "GUST")):
        severity = Severity.WARNING
    else:
        severity = Severity.INFO  # VCTS only

    parts = [_FLAG_ES[f] for f in flags if f in _FLAG_ES]
    if "GUST" in flags:
        parts.append(f"ráfagas {gust} kt ({gust * KT_TO_KMH:.0f} km/h)")
    text = ", ".join(parts)
    return Evaluation(
        key=AlertType.NOW,
        active=True,
        alert=Alert(
            key=AlertType.NOW,
            severity=severity,
            title="⛈️ Tiempo severo ahora",
            message=f"{reading.station} {reading.obs_time:%H:%M}Z: {text[:1].upper()}{text[1:]}",
            data={"raw": reading.raw, "flags": flags},
        ),
    )


# --------------------------------------------------------------------------- OFFICIAL (DMH)


def evaluate_dmh(reading: DmhReading, cfg: Config) -> list[Evaluation]:
    out = []
    for b in reading.relevant:
        key = f"{AlertType.OFFICIAL}:{b.kind}"
        out.append(
            Evaluation(
                key=key,
                active=True,
                alert=Alert(
                    key=key,
                    severity=Severity.WARNING,
                    title="📢 DMH: aviso meteorológico" if b.kind == "aviso" else "📢 DMH: boletín especial",
                    message=f"{b.phenomenon or b.text[:200]} ({' '.join(filter(None, [b.date, b.issued]))})",
                    dedupe_id=b.id,
                    data={"url": b.url},
                ),
            )
        )
    return out


# --------------------------------------------------------------------------- system


def source_down_alert(source: str, failures: int, last_error: str) -> Alert:
    return Alert(
        key=f"{AlertType.SOURCE_DOWN}:{source}",
        severity=Severity.INFO,
        title=f"weatheralert: fuente {source} caída",
        message=f"{failures} ejecuciones seguidas con error: {last_error[:160]}",
        dedupe_id="down",
        low_priority=True,
    )


def all_clear_alert(key: str, minutes: int) -> Alert:
    label = {AlertType.APPROACHING: "tormenta eléctrica", AlertType.NOW: "tiempo severo"}.get(key, key)
    return Alert(
        key=f"{key}:CLEAR",
        severity=Severity.INFO,
        title="✅ Fin de alerta",
        message=f"Sin {label} en los últimos {minutes} min. Todo despejado.",
        clears=key,
    )
