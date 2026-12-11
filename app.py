"""Vercel entrypoint: JSON API for the page in public/.

On Vercel, public/ is served by the CDN and only /api/* reaches this app. Locally
(`uv run uvicorn app:app --reload`) the app serves public/ itself.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from fastapi import FastAPI, Query
from fastapi.responses import JSONResponse

from weatheralert.config import PY_LAT_MAX, PY_LAT_MIN, PY_LON_MAX, PY_LON_MIN, in_paraguay
from weatheralert.panel import Hub, build_panel

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

app = FastAPI(title="weatheralert", docs_url=None, redoc_url=None, openapi_url=None)
hub = Hub()

# The CDN keeps each point's answer for a minute, so a crowd watching the same storm costs one
# function run per minute per ~1 km cell (coordinates are rounded to 0.01°).
CACHE = "public, max-age=30, s-maxage=60, stale-while-revalidate=60"


@app.get("/api/panel")
def panel(
    lat: float = Query(..., ge=-90, le=90),
    lon: float = Query(..., ge=-180, le=180),
    hours: int = Query(24, ge=1, le=48),
) -> JSONResponse:
    lat, lon = round(lat, 2), round(lon, 2)
    if not in_paraguay(lat, lon):
        return JSONResponse(
            {"error": f"El punto ({lat}, {lon}) está fuera de Paraguay. "
                      f"Latitud entre {PY_LAT_MIN} y {PY_LAT_MAX}, longitud entre {PY_LON_MIN} y {PY_LON_MAX}."},
            status_code=400,
            headers={"Cache-Control": "no-store"},
        )
    return JSONResponse(build_panel(hub, lat, lon, hours), headers={"Cache-Control": CACHE})


@app.get("/api/health")
def health() -> dict:
    return {"ok": True, "history": hub.history.name if hub.history else None}


if not os.environ.get("VERCEL"):  # local development only; Vercel serves public/ from its CDN
    from fastapi.staticfiles import StaticFiles

    app.mount("/", StaticFiles(directory=Path(__file__).parent / "public", html=True), name="public")
