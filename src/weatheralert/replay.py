"""Replay GLM logic over a past period, stepping like the 5-minute launchd schedule."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from weatheralert import dispatch, rules
from weatheralert.config import Config
from weatheralert.models import Alert, Evaluation
from weatheralert.sources import glm
from weatheralert.state import State

log = logging.getLogger(__name__)


@dataclass
class ReplayRow:
    at: datetime
    current: glm.WindowStats
    previous: glm.WindowStats
    rising: bool
    closer: bool
    evaluation: Evaluation
    notified: list[Alert]


def replay(cfg: Config, start: datetime, minutes: int, step_minutes: int) -> list[ReplayRow]:
    g = cfg.glm
    end = start + timedelta(minutes=minutes)
    fetch_from = start - timedelta(minutes=2 * g.window_minutes)
    s3 = glm.make_s3_client()
    keys = glm.list_keys(s3, g.bucket, g.product, fetch_from, end)
    if not keys:
        raise RuntimeError(f"no GLM files between {fetch_from:%Y-%m-%d %H:%M}Z and {end:%H:%M}Z")
    log.info("replay: downloading %d GLM files (%s → %s UTC)", len(keys), f"{fetch_from:%H:%M}", f"{end:%H:%M}")
    flashes = glm.download_flashes(s3, cfg, keys)
    log.info("replay: %d flashes within %g km", len(flashes), max(g.rings_km))

    state = State()  # fresh, in-memory: shows what dedupe/cooldown would have sent
    rows: list[ReplayRow] = []
    t = start
    while t <= end:
        cur = glm.window_stats(flashes, t, g.window_minutes, g.rings_km)
        prev = glm.window_stats(flashes, t - timedelta(minutes=g.window_minutes), g.window_minutes, g.rings_km)
        rising, closer = rules.glm_trend(cur, prev, cfg)
        ev = rules.evaluate_glm(cur, prev, cfg)
        p = dispatch.plan([ev], [], set(), state, t, cfg)
        for a in p.send:
            dispatch.mark_sent(a, state, t)
        rows.append(ReplayRow(t, cur, prev, rising, closer, ev, p.send))
        t += timedelta(minutes=step_minutes)
    return rows
