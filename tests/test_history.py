from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import httpx

from weatheralert.history import MemoryHistory, RedisHistory, from_env
from weatheralert.models import Observation

NOW = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)


def obs(code: str, minutes_ago: int, temp: float = 25.0) -> Observation:
    return Observation(code, NOW - timedelta(minutes=minutes_ago), temp_c=temp, qnh_hpa=1005.0, precip_mm=0.2, wind_kmh=10.0)


def test_memory_dedupes_orders_and_prunes() -> None:
    h = MemoryHistory(timedelta(hours=48))
    h.add([obs("A", 20), obs("A", 10), obs("B", 10)], NOW)
    h.add([obs("A", 10, temp=26.0), obs("A", 60 * 49)], NOW)  # revised reading; one too old
    s = h.series(["A", "B", "C"], NOW - timedelta(hours=1))
    assert [o.temp_c for o in s["A"]] == [25.0, 26.0]
    assert len(s["B"]) == 1 and s["C"] == []


def in_range(score: float, lo: str | float, hi: str | float) -> bool:
    """Redis score-range semantics: -inf/+inf and "(" for exclusive bounds."""

    def bound(v: str | float, inf: float) -> tuple[float, bool]:
        v = str(v)
        if v in ("-inf", "+inf"):
            return inf, False
        return (float(v[1:]), True) if v.startswith("(") else (float(v), False)

    (a, ax), (b, bx) = bound(lo, float("-inf")), bound(hi, float("inf"))
    return (score > a if ax else score >= a) and (score < b if bx else score <= b)


class FakeUpstash:
    """Just enough of the Upstash REST pipeline for sorted sets."""

    def __init__(self) -> None:
        self.zsets: dict[str, dict[str, float]] = {}

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer tok"
        out = []
        for cmd, key, *args in json.loads(request.content):
            z = self.zsets.setdefault(key, {})
            if cmd == "ZADD":
                z[args[1]] = float(args[0])
                out.append({"result": 1})
            elif cmd == "ZREMRANGEBYSCORE":
                gone = [m for m, s in z.items() if in_range(s, *args)]
                for m in gone:
                    del z[m]
                out.append({"result": len(gone)})
            elif cmd == "ZRANGEBYSCORE":
                out.append({"result": [m for m, s in sorted(z.items(), key=lambda x: x[1]) if in_range(s, *args)]})
            elif cmd == "EXPIRE":
                out.append({"result": 1})
            else:
                out.append({"error": f"unknown {cmd}"})
        return httpx.Response(200, json=out)


def test_redis_round_trip_replaces_revised_readings() -> None:
    fake = FakeUpstash()
    client = httpx.Client(transport=httpx.MockTransport(fake.handler))
    h = RedisHistory("https://example.upstash.io/", "tok", timedelta(hours=48), client=client)
    h.add([obs("A", 20), obs("A", 10)], NOW)
    h.add([obs("A", 10, temp=26.0)], NOW)
    s = h.series(["A", "B"], NOW - timedelta(hours=1))
    assert [o.temp_c for o in s["A"]] == [25.0, 26.0]
    assert s["A"][0] == obs("A", 20)
    assert s["B"] == []


def test_backend_from_env(monkeypatch) -> None:
    for k in ("KV_REST_API_URL", "KV_REST_API_TOKEN", "UPSTASH_REDIS_REST_URL", "UPSTASH_REDIS_REST_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    assert from_env(timedelta(hours=1)).name == "memoria"
    monkeypatch.setenv("UPSTASH_REDIS_REST_URL", "https://x.upstash.io")
    monkeypatch.setenv("UPSTASH_REDIS_REST_TOKEN", "t")
    assert from_env(timedelta(hours=1)).name == "redis"
