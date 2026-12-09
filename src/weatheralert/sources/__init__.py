"""Data sources. Each exposes a `fetch(...)` returning a typed reading with `summary()`."""

from __future__ import annotations

import time
from typing import Any

import httpx

USER_AGENT = "weatheralert/0.1 (personal severe-weather alerts; python-httpx)"


def http_get(
    client: httpx.Client, url: str, *, attempts: int = 2, backoff_s: float = 3.0, **kwargs: Any
) -> httpx.Response:
    """GET with a small retry on transport errors and 5xx (public APIs blip; we poll anyway)."""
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
