"""One polling cycle: fetch every source independently, evaluate, dispatch, persist."""

from __future__ import annotations

import logging
import threading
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
from weatheralert.obsdb import ObsDB
from weatheralert.sources import USER_AGENT, dmh, dmh_emas, glm, metar, openmeteo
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
    cfg: Config, client: httpx.Client, state: State, now: datetime, db: ObsDB | None = None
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

    def run_emas() -> tuple[Any, list[Evaluation]]:
        assert db is not None
        r = dmh_emas.fetch(cfg, client, db, now)
        return r, [rules.evaluate_emas(r, cfg, now)]

    def run_dmh() -> tuple[Any, list[Evaluation]]:
        r = dmh.fetch(cfg, client)
        return r, rules.evaluate_dmh(r, cfg)

    return [
        ("openmeteo", cfg.openmeteo.enabled, {AlertType.RISK}, run_openmeteo),
        ("glm", cfg.glm.enabled, {AlertType.APPROACHING}, run_glm),
        ("metar", cfg.metar.enabled, {AlertType.NOW}, run_metar),
        ("emas", cfg.emas.enabled, {AlertType.NOW}, run_emas),
        ("dmh", cfg.dmh.enabled, set(), run_dmh),
    ]


def run_parallel(
    jobs: list[tuple[str, Callable[[], Any]]], deadline_s: float
) -> dict[str, tuple[Any, BaseException | None, float]]:
    """Run each job in its own daemon thread; collect (result, error, seconds) by name.

    Daemon threads (not a pool) because a hung DNS lookup ignores HTTP timeouts and would
    otherwise keep the process alive; jobs still running at the deadline are abandoned.
    """
    results: dict[str, tuple[Any, BaseException | None, float]] = {}
    lock = threading.Lock()

    def worker(name: str, job: Callable[[], Any]) -> None:
        t0 = time.monotonic()
        try:
            out: tuple[Any, BaseException | None, float] = (job(), None, time.monotonic() - t0)
        except Exception as exc:  # noqa: BLE001 - sources are isolated by design
            out = (None, exc, time.monotonic() - t0)
        with lock:
            results.setdefault(name, out)

    threads = [threading.Thread(target=worker, args=job, name=f"source-{job[0]}", daemon=True) for job in jobs]
    for t in threads:
        t.start()
    end = time.monotonic() + deadline_s
    for t in threads:
        t.join(max(0.0, end - time.monotonic()))
    with lock:
        for name, _ in jobs:  # late finishers can no longer overwrite the timeout
            results.setdefault(name, (None, TimeoutError(f"no result after {deadline_s:.0f}s"), deadline_s))
        return dict(results)


def run_once(cfg: Config, dry_run: bool = False, now: datetime | None = None) -> RunReport:
    now = now or datetime.now(UTC)
    state = State.load(cfg.state_path)
    outcomes: list[SourceOutcome] = []
    failed_keys: set[str] = set()
    ok_keys: set[str] = set()
    system_alerts: list[Alert] = []

    db: ObsDB | None = None
    if cfg.emas.enabled:
        # Dry runs read the real history from a throwaway in-memory copy.
        db = ObsDB.scratch_copy(cfg.obs_db_path) if dry_run else ObsDB.open(cfg.obs_db_path)

    timeout = httpx.Timeout(cfg.http_timeout_s, connect=cfg.http_connect_timeout_s)
    with httpx.Client(timeout=timeout, headers={"User-Agent": USER_AGENT}) as client:
        sources = [s for s in _sources(cfg, client, state, now, db) if s[1]]
        results = run_parallel([(name, thunk) for name, _, _, thunk in sources], cfg.run_deadline_s)
        for name, _, keys, _ in sources:
            health = state.source(name)
            result, exc, seconds = results[name]
            if exc is not None:
                err = f"{type(exc).__name__}: {str(exc).splitlines()[0] if str(exc) else ''}"
                log.error("source %s failed: %s", name, err)
                log.debug("source %s traceback", name, exc_info=exc)
                health.consecutive_failures += 1
                health.last_error = err
                failed_keys |= keys
                outcomes.append(SourceOutcome(name, False, "", error=err, seconds=seconds))
                if health.consecutive_failures >= cfg.alerts.source_down_after:
                    system_alerts.append(
                        rules.source_down_alert(name, health.consecutive_failures, err)
                    )
                continue

            reading, evals = result
            ok_keys |= keys
            health.consecutive_failures = 0
            health.last_error = ""
            health.last_ok_at = now.timestamp()
            # Re-arm the "source down" notification for the next outage.
            state.alerts.pop(f"{AlertType.SOURCE_DOWN}:{name}", None)
            if name == "glm":
                state.glm = {"last_key": reading.last_key, "flashes": reading.flashes}
            outcomes.append(
                SourceOutcome(name, True, reading.summary(), evals, seconds=seconds, reading=reading)
            )
            log.info("%s: %s", name, reading.summary())

        evaluations = [e for o in outcomes for e in o.evaluations]
        # A key shared by several sources (NOW: METAR + EMAs) is unknown only if all of them failed.
        unknown_keys = failed_keys - ok_keys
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

    if db is not None:
        db.close()
    # Current conditions regardless of cooldowns (for `status` and the menu-bar app).
    current = dispatch.merge_same_key([e.alert for e in evaluations if e.alert is not None])
    level = max((a.severity for a in current), default=None)
    state.last_run = {
        "at": now.isoformat(),
        "dry_run": dry_run,
        "level": level.label if level else None,
        "current_alerts": [
            {"key": a.key, "severity": a.severity.label, "title": a.title, "message": a.message} for a in current
        ],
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
