"""Station observation history (the DMH feed only carries the latest observation per station).

Two backends:
- `RedisHistory`: Upstash Redis over its REST API, used when the Vercel/Upstash env vars are
  set (KV_REST_API_URL + KV_REST_API_TOKEN, or UPSTASH_REDIS_REST_URL + UPSTASH_REDIS_REST_TOKEN).
  One sorted set per station (`ema:<code>`), scored by observation epoch, trimmed to retention.
- `MemoryHistory`: in-process fallback. On Vercel it lives as long as a warm instance does,
  so charts and the gust-front rule only see what that instance collected.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Protocol

import httpx

from weatheralert.models import Observation

log = logging.getLogger(__name__)

_FIELDS = ("temp_c", "rh_pct", "qfe_hpa", "qnh_hpa", "precip_mm", "wind_dir", "wind_kmh")


def encode(o: Observation) -> str:
    return json.dumps([int(o.obs_time.timestamp()), *(getattr(o, f) for f in _FIELDS)], separators=(",", ":"))


def decode(code: str, member: str) -> Observation:
    t, *vals = json.loads(member)
    return Observation(code, datetime.fromtimestamp(t, UTC), **dict(zip(_FIELDS, vals, strict=True)))


class History(Protocol):
    name: str

    def add(self, observations: Sequence[Observation], now: datetime) -> None: ...

    def series(self, codes: Iterable[str], since: datetime) -> dict[str, list[Observation]]: ...


class MemoryHistory:
    name = "memoria"

    def __init__(self, retention: timedelta) -> None:
        self.retention = retention
        self._lock = threading.Lock()
        self._data: dict[str, dict[datetime, Observation]] = {}

    def add(self, observations: Sequence[Observation], now: datetime) -> None:
        cutoff = now - self.retention
        with self._lock:
            for o in observations:
                self._data.setdefault(o.station, {})[o.obs_time] = o
            for obs in self._data.values():
                for t in [t for t in obs if t < cutoff]:
                    del obs[t]

    def series(self, codes: Iterable[str], since: datetime) -> dict[str, list[Observation]]:
        with self._lock:
            return {
                c: [o for t, o in sorted(self._data.get(c, {}).items()) if t >= since]
                for c in codes
            }


class RedisHistory:
    name = "redis"

    def __init__(self, url: str, token: str, retention: timedelta, client: httpx.Client | None = None) -> None:
        self.url = url.rstrip("/")
        self.retention = retention
        self.client = client or httpx.Client(timeout=10.0)
        self.headers = {"Authorization": f"Bearer {token}"}

    def _pipeline(self, commands: list[list[str | int | float]]) -> list:
        if not commands:
            return []
        resp = self.client.post(f"{self.url}/pipeline", json=commands, headers=self.headers)
        resp.raise_for_status()
        out = resp.json()
        errors = [r["error"] for r in out if isinstance(r, dict) and r.get("error")]
        if errors:
            raise RuntimeError(f"redis: {errors[0]}")
        return [r.get("result") if isinstance(r, dict) else r for r in out]

    def add(self, observations: Sequence[Observation], now: datetime) -> None:
        cmds: list[list[str | int | float]] = []
        cutoff = int((now - self.retention).timestamp())
        ttl = int(self.retention.total_seconds()) + 3600
        for o in observations:
            key, score = f"ema:{o.station}", int(o.obs_time.timestamp())
            cmds.append(["ZREMRANGEBYSCORE", key, score, score])  # replace a revised reading
            cmds.append(["ZADD", key, score, encode(o)])
            cmds.append(["ZREMRANGEBYSCORE", key, "-inf", f"({cutoff}"])
            cmds.append(["EXPIRE", key, ttl])
        self._pipeline(cmds)

    def series(self, codes: Iterable[str], since: datetime) -> dict[str, list[Observation]]:
        codes = list(codes)
        lo = int(since.timestamp())
        results = self._pipeline([["ZRANGEBYSCORE", f"ema:{c}", lo, "+inf"] for c in codes])
        return {c: [decode(c, m) for m in (members or [])] for c, members in zip(codes, results, strict=True)}


def from_env(retention: timedelta) -> History:
    url = os.environ.get("KV_REST_API_URL") or os.environ.get("UPSTASH_REDIS_REST_URL")
    token = os.environ.get("KV_REST_API_TOKEN") or os.environ.get("UPSTASH_REDIS_REST_TOKEN")
    if url and token:
        return RedisHistory(url, token, retention)
    return MemoryHistory(retention)
