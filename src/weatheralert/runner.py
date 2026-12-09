"""One polling cycle: fetch every source independently, evaluate, dispatch, persist."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx

from weatheralert import dispatch, rules
from weatheralert.config import Config
from weatheralert.models import Alert, AlertType, Evaluation
from weatheralert.notify import Notifier
from weatheralert.sources import USER_AGENT, dmh, glm, metar, openmeteo
from weatheralert.state import State

log = logging.getLogger(__name__)


@dataclass
class SourceOutcome:
    name: str
    ok: bool
    summary: str
    evaluations: list[Evaluation] = field(default_factory=list)
    error: str = ""
    seconds: float = 0.0
    reading: Any = None


@dataclass
class RunReport:
    at: datetime
    outcomes: list[SourceOutcome]
    sent: list[tuple[Alert, list[str]]]
    suppressed: list[Alert]


def _sources(
    cfg: Config, client: httpx.Client, state: State, now: datetime
) -> list[tuple[str, bool, set[str], Callable[[], tuple[Any, list[Evaluation]]]]]:
    """(name, enabled, alert keys it owns, thunk returning (reading, evaluations))."""

    def run_openmeteo() -> tuple[Any, list[Evaluation]]:
        r = openmeteo.fetch(cfg, client)
        return r, [rules.evaluate_forecast(r, cfg)]

    def run_glm() -> tuple[Any, list[Evaluation]]:
        r = glm.fetch(cfg, state.glm, now)
        return r, [rules.evaluate_glm_reading(r, cfg)]

    def run_metar() -> tuple[Any, list[Evaluation]]:
        r = metar.fetch(cfg, client, now)
        return r, [rules.evaluate_metar(r, cfg)]

    def run_dmh() -> tuple[Any, list[Evaluation]]:
        r = dmh.fetch(cfg, client)
        return r, rules.evaluate_dmh(r, cfg)

    return [
        ("openmeteo", cfg.openmeteo.enabled, {AlertType.RISK}, run_openmeteo),
        ("glm", cfg.glm.enabled, {AlertType.APPROACHING}, run_glm),
        ("metar", cfg.metar.enabled, {AlertType.NOW}, run_metar),
        ("dmh", cfg.dmh.enabled, set(), run_dmh),
    ]


def run_once(cfg: Config, dry_run: bool = False, now: datetime | None = None) -> RunReport:
    now = now or datetime.now(UTC)
    state = State.load(cfg.state_path)
    outcomes: list[SourceOutcome] = []
    unknown_keys: set[str] = set()
    system_alerts: list[Alert] = []

    with httpx.Client(timeout=cfg.http_timeout_s, headers={"User-Agent": USER_AGENT}) as client:
        for name, enabled, keys, thunk in _sources(cfg, client, state, now):
            if not enabled:
                continue
            health = state.source(name)
            t0 = time.monotonic()
            try:
                reading, evals = thunk()
            except Exception as exc:  # noqa: BLE001 - sources are isolated by design
                err = f"{type(exc).__name__}: {str(exc).splitlines()[0] if str(exc) else ''}"
                log.error("source %s failed: %s", name, err)
                log.debug("source %s traceback", name, exc_info=True)
                health.consecutive_failures += 1
                health.last_error = err
                unknown_keys |= keys
                outcomes.append(
                    SourceOutcome(name, False, "", error=err, seconds=time.monotonic() - t0)
                )
                if health.consecutive_failures >= cfg.alerts.source_down_after:
                    system_alerts.append(
                        rules.source_down_alert(name, health.consecutive_failures, err)
                    )
                continue

            health.consecutive_failures = 0
            health.last_error = ""
            health.last_ok_at = now.timestamp()
            # Re-arm the "source down" notification for the next outage.
            state.alerts.pop(f"{AlertType.SOURCE_DOWN}:{name}", None)
            if name == "glm":
                state.glm = {"last_key": reading.last_key, "flashes": reading.flashes}
            outcomes.append(
                SourceOutcome(
                    name, True, reading.summary(), evals, seconds=time.monotonic() - t0, reading=reading
                )
            )
            log.info("%s: %s", name, reading.summary())

        evaluations = [e for o in outcomes for e in o.evaluations]
        p = dispatch.plan(evaluations, system_alerts, unknown_keys, state, now, cfg)

        notifier = Notifier(cfg.notify, client, dry_run=dry_run)
        if p.send and not notifier.backends():
            log.warning("alerts pending but no notification backend is enabled")
        sent: list[tuple[Alert, list[str]]] = []
        for alert in p.send:
            via = notifier.send(alert)
            if via:
                dispatch.mark_sent(alert, state, now)
            sent.append((alert, via))
            state.record(_history_entry(now, alert, via, suppressed=False))
            log.info(
                "%s %s [%s] via %s: %s",
                "dry-run alert" if dry_run else "alert", alert.key, alert.severity.label, via, alert.message,
            )
        for alert in p.consume:
            dispatch.mark_sent(alert, state, now)
        for alert in p.suppressed:
            state.record(_history_entry(now, alert, [], suppressed=True))

    state.last_run = {
        "at": now.isoformat(),
        "dry_run": dry_run,
        "sources": {
            o.name: {
                "ok": o.ok,
                "summary": o.summary,
                "error": o.error,
                "seconds": round(o.seconds, 2),
                "active": {e.key: e.active for e in o.evaluations},
            }
            for o in outcomes
        },
    }
    if dry_run:
        log.info("dry run: state not saved")
    else:
        state.save(cfg.state_path)
    return RunReport(at=now, outcomes=outcomes, sent=sent, suppressed=p.suppressed)


def _history_entry(now: datetime, alert: Alert, via: list[str], suppressed: bool) -> dict[str, Any]:
    return {
        "at": now.isoformat(),
        "key": alert.key,
        "severity": alert.severity.label,
        "title": alert.title,
        "message": alert.message,
        "via": via,
        "suppressed": suppressed,
    }
