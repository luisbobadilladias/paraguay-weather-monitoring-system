# Tormentas Paraguay: lightning, radar and storm alerts for any point in Paraguay

A small web app. Visitors pick a point in Paraguay (their location, a click on the map, or typed
coordinates) and see:

- **Lightning** from the GOES-19 satellite (GLM) for the last 30 min, with 20/50/100 km rings around
  the point and a distance-over-time chart (dots moving down = storm approaching).
- **Radar** (RainViewer composite, animated, last 2 h).
- **DMH automatic stations** near the point: temperature, pressure, wind and rain rate.
- **Open-Meteo forecast** for the point: CAPE, gusts, precipitation for the next 24 h.
- **Alerts for the point**, evaluated on every refresh:
  - *Lightning*: storm within 50 km and growing or approaching; severe within 20 km.
  - *Stations*: gust front, strong sustained wind, or heavy rain at a station within 25 km.
  - *Forecast*: thunderstorm risk in the next 6 h.

  With the browser's permission, the page also raises a notification while the tab is open. There is
  no server push.

The page refreshes every minute. Coordinates are rounded to ~1 km before reaching the API, and the
chosen point is kept only in the browser (localStorage and the page URL).

## Run locally

```bash
uv sync
uv run uvicorn app:app --reload          # http://127.0.0.1:8000/
uv run pytest
```

The first request after a start takes ~10 s, because it downloads the last 30 min of lightning
files (~90 × 430 KB). After that, each refresh only fetches new files.

## Deploy on Vercel (free Hobby plan)

The repo is a standard Vercel FastAPI project. `app.py` is the function entrypoint, and `public/`
is served from the CDN.

```bash
npx vercel@latest            # link + preview deployment
npx vercel@latest --prod     # production
```

Or import the GitHub repo in the Vercel dashboard; no build settings are needed.

**Station history (optional, recommended).** The DMH feed only publishes the latest reading of
each station, so the app has to store readings itself to draw station charts and detect gust
fronts (which compare consecutive readings). Without a database, a warm function instance keeps
history in memory, but a cold start loses it. To persist 48 h of history, add **Upstash Redis** from
the Vercel Marketplace (free tier) to the project. It injects `KV_REST_API_URL` / `KV_REST_API_TOKEN`
(or `UPSTASH_REDIS_REST_*`), which the app picks up automatically. Check which backend is in use at
`/api/health`.

**What keeps it free.** On the Hobby plan (non-commercial use), the function only runs when someone
loads the page. Answers are cached by the CDN for 60 s per ~1 km cell, and the lightning, station
and forecast data are shared in memory between requests. Nothing runs on a schedule.

## How it works

```
app.py                         FastAPI: GET /api/panel?lat&lon&hours, GET /api/health
public/index.html              the page (Leaflet + Chart.js from CDNs)
weatheralert/
  panel.py                     Hub (shared caches) + build_panel (per-point JSON)
  rules.py                     alert rules: forecast RISK, lightning APPROACHING, stations NOW
  history.py                   station history: Upstash Redis (REST) or in-memory
  config.py                    thresholds, Paraguay bounds
  sources/glm.py               GOES-19 GLM over HTTPS: incremental region cache, per-point stats
  sources/dmh_emas.py          DMH stations feed
  sources/openmeteo.py         forecast
```

### Lightning (GLM)

All flashes inside Paraguay plus a ~120 km margin are kept for 30 min as (time, lat, lon) and
refreshed at most once a minute. Each 20-s file is downloaded and parsed once per warm instance.
Distances and bearings to the chosen point are computed per request. The rule compares the last
10 min with the 10 min before:

- **Warning:** ≥ 5 flashes within 50 km, and the count is rising or the nearest flash is ≥ 5 km closer.
- **Severe:** the same, with a flash within 20 km; or ≥ 3 flashes within 20 km even without a trend.

Degraded-quality flashes (`flash_quality_flag` 1/3/5) are kept: they are real, very large flashes
from intense storms.

### DMH automatic stations (EMAs)

These facts were checked against the live feed (Dec 2026). Several differ from what you might assume:

- **~99 stations nationwide**, but many are hours or days behind, and some have no data.
- **`precipitacion` is the amount for the 10-min interval** ending at the observation time, not a
  running total. Rain rate is `max(10-min amount × 6, sum of the last 60 min)`.
- **Wind is in m/s** and is converted to km/h. `valor` can be `"Calmo"` (read as 0). There is no gust field.
- **QNH/QFE have an empty unit**; the values are hPa and are sanity-checked to 500–1100.
- **`tiene_datos` is `"si"`/`"no"`**, not a boolean.
- **Observations are on a 10-min grid but arrive 20–60 min late**, and only the latest one is
  published. Stations older than 45 min are shown as out of date and not used for alerts.

Stations within 25 km of the point feed the alert rule. If there are none, the 3 nearest are shown
for reference.

## Data sources and licences

- [NOAA GOES-19 GLM L2 LCFA](https://registry.opendata.aws/noaa-goes/), NOAA Open Data Dissemination on AWS (public).
- [DMH Paraguay EMAs feed](https://www.meteorologia.gov.py/emas/data.json), the public JSON of DMH's automatic stations. The host is sometimes unreachable for hours; the page then shows the source as failing.
- [Open-Meteo](https://open-meteo.com/) forecast API: "Weather data by Open-Meteo.com", **CC BY 4.0**, free for non-commercial use.
- [RainViewer](https://www.rainviewer.com/api.html) radar tiles: free for personal/community use, attribution required, zoom capped at 7.
- Basemap: Esri World Gray Canvas (attribution required).

**Caveats.** This is an early-warning aid, not a replacement for official DMH warnings. GLM detects
weakly electrified storms less reliably, so a storm with few flashes can still bring rain and gusts.
Paraguay has no working weather radar of its own, so radar coverage over much of the country is
partial or missing.
