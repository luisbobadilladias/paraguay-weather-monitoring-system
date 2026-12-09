"""METAR via the aviationweather.gov Data API. https://aviationweather.gov/data/api/"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime

import httpx

from weatheralert.config import Config
from weatheralert.sources import http_get

KT_TO_KMH = 1.852

# Present-weather group: optional intensity/proximity, optional descriptor, phenomena.
_WX_RE = re.compile(
    r"^(\+|-|VC)?(MI|PR|BC|DR|BL|SH|TS|FZ)?"
    r"((DZ|RA|SN|SG|IC|PL|GR|GS|UP|BR|FG|FU|VA|DU|SA|HZ|PY|PO|SQ|FC|SS|DS)*)$"
)
_GUST_RE = re.compile(r"\b(?:\d{3}|VRB)\d{2,3}G(\d{2,3})KT\b")


@dataclass
class MetarReading:
    station: str
    obs_time: datetime
    raw: str
    wx_tokens: list[str]
    wind_kt: int | None
    gust_kt: int | None
    flags: list[str] = field(default_factory=list)  # TS, VCTS, +RA, GR, GS, SQ, GUST
    stale: bool = False

    def summary(self) -> str:
        age = "STALE " if self.stale else ""
        flags = ",".join(self.flags) or "none"
        return f"{age}{self.raw}  [flags: {flags}]"


def parse_wx_tokens(raw: str) -> list[str]:
    """Extract present-weather groups from a raw METAR (ignores RMK and RE* groups)."""
    body = raw.split(" RMK", 1)[0]
    tokens = []
    for tok in body.split()[2:]:  # skip METAR/SPECI type or station + time
        if tok in {"METAR", "SPECI", "AUTO", "COR", "NOSIG", "CAVOK"} or tok.startswith("RE"):
            continue
        m = _WX_RE.match(tok)
        if m and (m.group(2) or m.group(3)) and not tok.isdigit():
            tokens.append(tok)
    return tokens


def detect_flags(wx_tokens: list[str], gust_kt: int | None, gust_threshold_kt: int) -> list[str]:
    flags: list[str] = []

    def add(flag: str) -> None:
        if flag not in flags:
            flags.append(flag)

    for tok in wx_tokens:
        if tok.startswith("VC") and "TS" in tok:
            add("VCTS")
        elif "TS" in tok:
            add("TS")
        if tok.startswith("+") and "RA" in tok:
            add("+RA")
        if "GR" in tok:
            add("GR")
        if "GS" in tok:
            add("GS")
        if "SQ" in tok:
            add("SQ")
    if gust_kt is not None and gust_kt >= gust_threshold_kt:
        add("GUST")
    return flags


def parse(item: dict, cfg: Config, now: datetime) -> MetarReading:
    raw: str = item.get("rawOb", "")
    if item.get("wxString"):
        wx_tokens = str(item["wxString"]).split()
    else:
        wx_tokens = parse_wx_tokens(raw)

    gust = item.get("wgst")
    if gust is None and (m := _GUST_RE.search(raw)):
        gust = int(m.group(1))
    wind = item.get("wspd")
    obs_time = datetime.fromtimestamp(int(item["obsTime"]), tz=UTC)
    stale = (now - obs_time).total_seconds() > cfg.metar.max_age_minutes * 60
    return MetarReading(
        station=item.get("icaoId", cfg.metar.station),
        obs_time=obs_time,
        raw=raw,
        wx_tokens=wx_tokens,
        wind_kt=int(wind) if isinstance(wind, (int, float)) else None,
        gust_kt=int(gust) if gust is not None else None,
        flags=[] if stale else detect_flags(wx_tokens, gust, cfg.metar.gust_kt),
        stale=stale,
    )


def fetch(cfg: Config, client: httpx.Client, now: datetime) -> MetarReading:
    resp = http_get(client, cfg.metar.url, params={"ids": cfg.metar.station, "format": "json"})
    data = resp.json() if resp.content else []
    if not data:
        raise RuntimeError(f"no METAR returned for {cfg.metar.station}")
    latest = max(data, key=lambda d: int(d.get("obsTime", 0)))
    reading = parse(latest, cfg, now)
    if reading.stale:
        # No current observation = blind "NOW" horizon: count it as a source failure.
        age_min = (now - reading.obs_time).total_seconds() / 60
        raise RuntimeError(f"latest {reading.station} METAR is {age_min:.0f} min old: {reading.raw}")
    return reading
