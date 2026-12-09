"""Decide which alerts actually go out: cooldowns, severity escalation, all-clear, quiet hours.

`plan()` only reads alert state (and updates `last_active_at`); `mark_sent()` commits a
delivered alert. That way a failed delivery is retried on the next run.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, time
from zoneinfo import ZoneInfo

from weatheralert.config import Config
from weatheralert.models import Alert, AlertType, Evaluation, Severity
from weatheralert.rules import all_clear_alert
from weatheralert.state import State

log = logging.getLogger(__name__)


@dataclass
class Plan:
    send: list[Alert] = field(default_factory=list)
    suppressed: list[Alert] = field(default_factory=list)  # quiet hours
    # Quiet-hours all-clears are consumed silently (no stale "all clear" at 7am).
    consume: list[Alert] = field(default_factory=list)


def in_quiet_hours(now: datetime, cfg: Config) -> bool:
    a = cfg.alerts
    if not a.quiet_hours_enabled:
        return False
    local = now.astimezone(ZoneInfo(cfg.location.timezone)).time()
    start, end = time.fromisoformat(a.quiet_start), time.fromisoformat(a.quiet_end)
    if start <= end:
        return start <= local < end
    return local >= start or local < end  # wraps midnight


def _should_send(alert: Alert, state: State, now_ts: float, cfg: Config) -> bool:
    st = state.alerts.get(alert.key)
    if st is None:
        return True
    if alert.dedupe_id is not None:
        return alert.dedupe_id != st.last_dedupe_id
    if st.last_sent_at is None:
        return True
    if st.last_severity is not None and alert.severity > st.last_severity:
        return True  # escalation bypasses cooldown
    return now_ts - st.last_sent_at >= cfg.alerts.cooldown_for(alert.key) * 60


def merge_same_key(alerts: list[Alert]) -> list[Alert]:
    """Several sources can raise the same alert type (e.g. NOW from METAR and the EMAs):
    send one notification with the highest severity and both messages."""
    slot: dict[str, int] = {}  # key -> index in `out`
    out: list[Alert] = []
    for a in alerts:
        if a.dedupe_id is not None or a.key not in slot:
            if a.dedupe_id is None:
                slot[a.key] = len(out)
            out.append(a)
            continue
        cur = out[slot[a.key]]
        top, other = (a, cur) if a.severity > cur.severity else (cur, a)
        out[slot[a.key]] = Alert(
            key=a.key,
            severity=top.severity,
            title=top.title,
            message=f"{top.message} · {other.message}",
            low_priority=cur.low_priority and a.low_priority,
            data={"merged": [cur.data, a.data]},
        )
    return out


def plan(
    evaluations: Iterable[Evaluation],
    extra_alerts: Iterable[Alert],
    unknown_keys: set[str],
    state: State,
    now: datetime,
    cfg: Config,
) -> Plan:
    """
    evaluations: rule outputs for sources that ran OK this time.
    extra_alerts: system alerts (source down).
    unknown_keys: alert keys whose source failed this run (no all-clear decisions for them).
    """
    now_ts = now.timestamp()
    quiet = in_quiet_hours(now, cfg)
    out = Plan()
    evaluations = list(evaluations)
    active_keys = {e.key for e in evaluations if e.active}

    for key in active_keys:
        state.alert(key).last_active_at = now_ts

    candidates = merge_same_key([e.alert for e in evaluations if e.alert is not None] + list(extra_alerts))
    for alert in candidates:
        if not _should_send(alert, state, now_ts, cfg):
            continue
        if quiet and alert.severity < Severity.SEVERE:
            log.info("quiet hours: suppressing %s (%s)", alert.key, alert.severity.label)
            out.suppressed.append(alert)
            continue
        out.send.append(alert)

    for key in AlertType.WITH_ALL_CLEAR:
        st = state.alerts.get(key)
        if st is None or not st.notified_active or key in active_keys or key in unknown_keys:
            continue
        last_active = st.last_active_at or st.last_sent_at or now_ts
        if now_ts - last_active >= cfg.alerts.all_clear_minutes * 60:
            clear = all_clear_alert(key, cfg.alerts.all_clear_minutes)
            (out.consume if quiet else out.send).append(clear)
    return out


def mark_sent(alert: Alert, state: State, now: datetime) -> None:
    now_ts = now.timestamp()
    if alert.clears:
        st = state.alert(alert.clears)
        st.notified_active = False
        st.last_sent_at = None  # a new episode may alert immediately
        st.last_severity = None
        return
    st = state.alert(alert.key)
    # We only send on cooldown expiry or escalation, so the last *sent* severity is the
    # reference for the next escalation check.
    st.last_sent_at = now_ts
    st.last_severity = int(alert.severity)
    st.last_dedupe_id = alert.dedupe_id
    if alert.key in AlertType.WITH_ALL_CLEAR:
        st.notified_active = True
