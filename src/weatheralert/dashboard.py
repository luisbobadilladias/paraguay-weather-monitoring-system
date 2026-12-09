"""Local web dashboard: radar map, lightning, nearby stations and charts.

A stdlib HTTP server on 127.0.0.1 serving one HTML page (dashboard.html) plus a JSON
snapshot built from the same state.json + SQLite the menu bar reads. Read-only: the
launchd `run-once` job stays the only writer. The page pulls radar tiles from RainViewer
and its JS libraries (Leaflet, Chart.js) from CDNs, so it needs internet like the rest.
"""

from __future__ import annotations

import copy
import json
import logging
import threading
import time
import webbrowser
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx

from weatheralert.config import Config
from weatheralert.geo import destination
from weatheralert.obsdb import ObsDB
from weatheralert.sources import USER_AGENT, openmeteo
from weatheralert.state import State
from weatheralert.views import build_menu_view, station_rows

log = logging.getLogger(__name__)

DEFAULT_PORT = 8765
FORECAST_TTL_S = 600
FORECAST_HOURS = 24  # the RISK rule only looks 12 h ahead; the charts show a full day
MAX_HOURS = 48


def _ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def _station_series(cfg: Config, now: datetime, hours: int) -> tuple[list[dict], dict[str, dict]]:
    path = cfg.obs_db_path
    if not cfg.emas.enabled or not path.exists():
        return [], {}
    db = ObsDB.scratch_copy(path)  # never hold a lock on the live DB
    try:
        stations = [s for s in db.stations() if s.dist_km <= cfg.emas.radius_km]
        series = db.series([s.code for s in stations], now - timedelta(hours=hours))
    finally:
        db.close()
    meta = [
        {"code": s.code, "name": s.short_name, "dist_km": round(s.dist_km, 1), "lat": s.lat, "lon": s.lon}
        for s in stations
    ]
    out = {
        code: {
            "t": [_ms(o.obs_time) for o in obs],
            "temp_c": [o.temp_c for o in obs],
            "qnh_hpa": [o.qnh_hpa for o in obs],
            "wind_kmh": [o.wind_kmh for o in obs],
            # 10-min amount scaled to an hourly rate, the same reading the NOW rule uses.
            "rain_mm_h": [None if o.precip_mm is None else round(o.precip_mm * 6, 1) for o in obs],
        }
        for code, obs in series.items()
    }
    return meta, out


def _flashes(cfg: Config, state: State, now: datetime) -> list[dict]:
    loc = cfg.location
    out = []
    for t, dist, bearing in state.glm.get("flashes", []):
        lat, lon = destination(loc.lat, loc.lon, bearing, dist)
        out.append({"t": int(t * 1000), "dist_km": round(dist, 1), "bearing": round(bearing),
                    "lat": round(lat, 4), "lon": round(lon, 4), "age_min": round((now.timestamp() - t) / 60, 1)})
    return out


def build_snapshot(cfg: Config, state: State, now: datetime, hours: int = 24,
                   forecast: dict | None = None) -> dict[str, Any]:
    """Everything the page renders, as plain JSON."""
    hours = max(1, min(hours, MAX_HOURS, cfg.emas.retention_hours))
    rows = station_rows(cfg, now)
    view = build_menu_view(cfg, state, now, rows)
    meta, series = _station_series(cfg, now, hours)
    latest = {r.name: r for r in rows}
    for m in meta:
        r = latest.get(m["name"])
        m["obs_time"] = _ms(r.obs_time) if r and r.obs_time else None
        m["age_min"] = None if not r or r.age_min is None else round(r.age_min)
        m["stale"] = True if not r else r.stale
        m["text"] = r.text if r else "sin datos"
    lr = state.last_run
    sources = {
        name: {**s, "failures": state.sources[name].consecutive_failures if name in state.sources else 0}
        for name, s in lr.get("sources", {}).items()
    }
    return {
        "now": _ms(now),
        "location": asdict(cfg.location),
        "rings_km": cfg.glm.rings_km,
        "alert_radius_km": cfg.glm.alert_radius_km,
        "emas_radius_km": cfg.emas.radius_km,
        "hours": hours,
        "thresholds": {
            "sustained_wind_kmh": cfg.emas.sustained_wind_kmh,
            "rain_rate_mm_h": cfg.emas.rain_rate_mm_h,
            "severe_rain_rate_mm_h": cfg.emas.severe_rain_rate_mm_h,
        },
        "run": {
            "at": lr.get("at"),
            "level": lr.get("level"),
            "header": view.header,
            "icon": view.icon,
            "alerts": lr.get("current_alerts", []),
            "problems": view.problems,
            "sources": sources,
        },
        "history": list(reversed(state.history)),
        "flashes": _flashes(cfg, state, now),
        "stations": meta,
        "series": series,
        "forecast": forecast,
    }


class _ForecastCache:
    """Open-Meteo is fetched at most every FORECAST_TTL_S, whatever the page refresh rate."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = copy.deepcopy(cfg)
        self.cfg.openmeteo.forecast_hours = max(cfg.openmeteo.forecast_hours, FORECAST_HOURS)
        self.lock = threading.Lock()
        self.at = 0.0
        self.value: dict | None = None

    def get(self) -> dict:
        with self.lock:
            if self.value is None or time.monotonic() - self.at > FORECAST_TTL_S:
                self.value = self._fetch()
                self.at = time.monotonic()
            return self.value

    def _fetch(self) -> dict:
        timeout = httpx.Timeout(self.cfg.http_timeout_s, connect=self.cfg.http_connect_timeout_s)
        try:
            with httpx.Client(timeout=timeout, headers={"User-Agent": USER_AGENT}) as client:
                reading = openmeteo.fetch(self.cfg, client)
        except Exception as exc:  # noqa: BLE001 - the page shows the error instead of a chart
            log.warning("dashboard: forecast failed: %s", exc)
            return {"error": f"{type(exc).__name__}: {exc}"}
        hrs = reading.hours
        return {
            "t": [_ms(h.time) for h in hrs],
            "cape": [h.cape for h in hrs],
            "lifted_index": [h.lifted_index for h in hrs],
            "gust_kmh": [h.gust_kmh for h in hrs],
            "precip_mm": [h.precip_mm for h in hrs],
            "weather_code": [h.weather_code for h in hrs],
        }


def make_server(cfg: Config, host: str = "127.0.0.1", port: int = DEFAULT_PORT) -> ThreadingHTTPServer:
    page = resources.files("weatheralert").joinpath("dashboard.html").read_bytes()
    forecast = _ForecastCache(cfg)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - stdlib name
            url = urlparse(self.path)
            if url.path in ("/", "/index.html"):
                self._send(200, "text/html; charset=utf-8", page)
            elif url.path == "/api/snapshot":
                try:
                    hours = int(parse_qs(url.query).get("hours", ["24"])[0])
                    snap = build_snapshot(cfg, State.load(cfg.state_path), datetime.now(UTC), hours, forecast.get())
                    body = json.dumps(snap, ensure_ascii=False).encode()
                    self._send(200, "application/json; charset=utf-8", body)
                except Exception as exc:  # noqa: BLE001
                    log.exception("dashboard: snapshot failed")
                    self._send(500, "application/json", json.dumps({"error": str(exc)}).encode())
            else:
                self._send(404, "text/plain", b"not found")

        def _send(self, code: int, ctype: str, body: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *args: Any) -> None:
            log.debug("dashboard: " + fmt, *args)

    return ThreadingHTTPServer((host, port), Handler)


def url_for(port: int = DEFAULT_PORT) -> str:
    return f"http://127.0.0.1:{port}/"


def start_in_background(cfg: Config, port: int = DEFAULT_PORT) -> ThreadingHTTPServer | None:
    """For the menu-bar app. Returns None if the port is taken (e.g. a `dashboard` already running)."""
    try:
        server = make_server(cfg, port=port)
    except OSError as exc:
        log.warning("dashboard: port %s unavailable (%s); using whatever serves it", port, exc)
        return None
    threading.Thread(target=server.serve_forever, name="dashboard", daemon=True).start()
    log.info("dashboard: serving %s", url_for(port))
    return server


def serve(cfg: Config, port: int = DEFAULT_PORT, open_browser: bool = True) -> None:
    """Foreground server for `weatheralert dashboard`. If the menu bar already serves it, just open it."""
    try:
        server = make_server(cfg, port=port)
    except OSError:
        print(f"{url_for(port)} is already being served (menu-bar app?); opening it")
        if open_browser:
            webbrowser.open(url_for(port))
        return
    print(f"weatheralert dashboard on {url_for(port)} (Ctrl-C to stop)")
    if open_browser:
        threading.Timer(0.5, webbrowser.open, args=(url_for(port),)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
