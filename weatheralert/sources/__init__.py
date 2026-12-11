"""Data sources."""

from __future__ import annotations

import time
from typing import Any

import httpx

USER_AGENT = "weatheralert/0.2 (Paraguay severe-weather panel; python-httpx)"


def make_client(timeout_s: float = 20.0, connect_s: float = 5.0) -> httpx.Client:
    return httpx.Client(
        timeout=httpx.Timeout(timeout_s, connect=connect_s),
        headers={"User-Agent": USER_AGENT},
        limits=httpx.Limits(max_connections=32, max_keepalive_connections=32),
    )


def http_get(
    client: httpx.Client, url: str, *, attempts: int = 2, backoff_s: float = 1.0, **kwargs: Any
) -> httpx.Response:
    """GET with a small retry on transport errors and 5xx (public APIs blip)."""
    for attempt in range(1, attempts + 1):
        try:
            resp = client.get(url, **kwargs)
            if resp.status_code < 500 or attempt == attempts:
                resp.raise_for_status()
                return resp
        except httpx.TransportError:
            if attempt == attempts:
                raise
        time.sleep(backoff_s * attempt)
    raise AssertionError("unreachable")
