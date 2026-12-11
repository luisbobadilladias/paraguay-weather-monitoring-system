from __future__ import annotations

from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

import app as app_module
from weatheralert.config import Config
from weatheralert.history import MemoryHistory
from weatheralert.panel import Hub

from conftest import load_json


@pytest.fixture
def client(monkeypatch) -> TestClient:
    payload = load_json("emas_2026-12-09T1206Z.json")

    def handler(request: httpx.Request) -> httpx.Response:
        if "meteorologia.gov.py" in request.url.host:
            return httpx.Response(200, json=payload)
        return httpx.Response(404)

    hub = Hub(cfg=Config(), client=httpx.Client(transport=httpx.MockTransport(handler)),
              history=MemoryHistory(timedelta(hours=48)))
    monkeypatch.setattr(app_module, "hub", hub)
    return TestClient(app_module.app)


def test_panel_rejects_points_outside_paraguay(client: TestClient) -> None:
    r = client.get("/api/panel", params={"lat": -34.6, "lon": -58.4})  # Buenos Aires
    assert r.status_code == 400 and "fuera de Paraguay" in r.json()["error"]
    assert r.headers["cache-control"] == "no-store"


def test_panel_rounds_point_and_is_cacheable(client: TestClient) -> None:
    r = client.get("/api/panel", params={"lat": -25.28576, "lon": -57.61212})
    assert r.status_code == 200
    body = r.json()
    assert body["location"] == {"lat": -25.29, "lon": -57.61}  # ~1 km: no exact addresses
    assert "s-maxage=60" in r.headers["cache-control"]
    assert set(body["sources"]) == {"rayos", "estaciones", "pronostico"}


def test_page_is_served_locally(client: TestClient) -> None:
    r = client.get("/")
    assert r.status_code == 200 and "Tormentas Paraguay" in r.text
