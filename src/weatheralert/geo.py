"""Great-circle helpers. Work on floats or numpy arrays."""

from __future__ import annotations

import numpy as np

EARTH_RADIUS_KM = 6371.0088
_COMPASS_ES = ["N", "NE", "E", "SE", "S", "SO", "O", "NO"]


def haversine_km(lat1, lon1, lat2, lon2):  # type: ignore[no-untyped-def]
    p1, p2 = np.radians(lat1), np.radians(lat2)
    dphi = p2 - p1
    dlmb = np.radians(np.asarray(lon2) - np.asarray(lon1))
    a = np.sin(dphi / 2) ** 2 + np.cos(p1) * np.cos(p2) * np.sin(dlmb / 2) ** 2
    return 2 * EARTH_RADIUS_KM * np.arcsin(np.sqrt(a))


def bearing_deg(lat1, lon1, lat2, lon2):  # type: ignore[no-untyped-def]
    """Initial bearing from point 1 to point 2, degrees clockwise from north."""
    p1, p2 = np.radians(lat1), np.radians(lat2)
    dlmb = np.radians(np.asarray(lon2) - np.asarray(lon1))
    x = np.sin(dlmb) * np.cos(p2)
    y = np.cos(p1) * np.sin(p2) - np.sin(p1) * np.cos(p2) * np.cos(dlmb)
    return (np.degrees(np.arctan2(x, y)) + 360.0) % 360.0


def compass_es(bearing: float) -> str:
    """8-point compass label in Spanish (O = oeste)."""
    return _COMPASS_ES[int((bearing % 360) / 45.0 + 0.5) % 8]


def destination(lat: float, lon: float, bearing: float, dist_km: float) -> tuple[float, float]:
    """Point at dist_km along bearing from (lat, lon). Used by tests/fixtures."""
    d = dist_km / EARTH_RADIUS_KM
    b = np.radians(bearing)
    p1, l1 = np.radians(lat), np.radians(lon)
    p2 = np.arcsin(np.sin(p1) * np.cos(d) + np.cos(p1) * np.sin(d) * np.cos(b))
    l2 = l1 + np.arctan2(np.sin(b) * np.sin(d) * np.cos(p1), np.cos(d) - np.sin(p1) * np.sin(p2))
    return float(np.degrees(p2)), float(np.degrees(l2))
