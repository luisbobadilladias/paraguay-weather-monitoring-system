# weatheralert: severe-weather alerts for Asunción

A small local Python job for macOS. Every 5 minutes (launchd) it polls free weather sources
and, when a threshold is crossed, sends a macOS notification and a push to your phone
(ntfy, optionally Pushover). There are no servers and no Docker.

| Horizon | Alert | Source | Fires when (defaults, all in `config.toml`) |
|---|---|---|---|
| Hours ahead | `RISK` "Riesgo de tormenta hoy" | Open-Meteo forecast | any hour in the next 6 h with gusts ≥ 60 km/h, **or** CAPE ≥ 1500 J/kg with WMO code ≥ 95, **or** precip ≥ 20 mm/h. Severe on hail codes (96/99) or gusts ≥ 90 km/h |
| 0–60 min | `APPROACHING` "Tormenta a 35 km al O, acercándose — 42 rayos en 10 min" | GOES-19 GLM lightning | ≥ 5 flashes within 50 km in the last 10 min **and** (count rising **or** nearest flash ≥ 5 km closer than the previous 10 min). Severe if any flash is ≤ 20 km away, or if ≥ 3 flashes are ≤ 20 km away even with no trend (storm parked overhead) |
| Now | `NOW` "Tiempo severo ahora" | METAR SGAS | TS, +RA, GS, or gust ≥ 40 kt → warning. GR, SQ, or gust ≥ 50 kt → severe. VCTS only → info |
| Now | `NOW` "EMAs DMH: …" | DMH automatic stations within 25 km | gust front (temperature drop ≥ 4 °C within 15 min **plus** QNH jump ≥ 1.5 hPa **or** a wind spike), sustained wind ≥ 50 km/h (severe ≥ 70), rain rate ≥ 20 mm/h (severe ≥ 40, raudales risk). If 2 or more stations trigger within 15 min, severity goes up one level |
| Official | `OFFICIAL` "DMH: aviso / boletín" | meteorologia.gov.py (scrape, off by default) | a new aviso/boletín whose text mentions Central, Asunción, or the whole country |

**Notification policy**
- The same alert type is sent at most once per 60 min, unless its severity increases.
- An "all clear" goes out once `APPROACHING`/`NOW` has been gone for 30 min. A storm that's still inside the 50 km ring, even if it isn't moving closer, counts as "not gone".
- During quiet hours, only severe alerts go through.
- After 3 failed runs in a row, a source triggers a single low-priority "source X down" push.
- When several sources raise the same alert type in one run (METAR and the EMAs both raise `NOW`), they're merged into one notification at the highest severity.

## Setup

```bash
# 1. Python env (uv downloads Python 3.12 if needed)
uv sync

# 2. Better macOS notifications (sound, grouping). Optional: allow it in System Settings (see
#    below); until then, or without it, notifications fall back to osascript.
brew install terminal-notifier

# 3. Config
uv run weatheralert init-config          # -> ~/Library/Application Support/weatheralert/config.toml
$EDITOR ~/Library/Application\ Support/weatheralert/config.toml
```

**Phone push via ntfy (free, no account needed):**
1. Install the **ntfy** app (iOS App Store / Google Play).
2. Choose an unguessable topic, e.g. `asu-wx-7f3k9q2m`. Topics on ntfy.sh are public, so the name is effectively a password.
3. In the app: **+** → Subscribe to topic → that name (server `ntfy.sh`).
4. Put the same name in `[notify.ntfy] topic = "..."`.

Priority mapping: info → 3, warning → 4, severe → 5 (urgent, bypasses Do Not Disturb if you allow
it in the app), source-down → 2. Pushover is optional: set `[notify.pushover]`.

```bash
# 4. Check it end-to-end
uv run weatheralert test-notify                # real notification on Mac + phone
uv run weatheralert run-once --dry-run         # live data, prints instead of sending

# 5. Schedule it (writes ~/Library/LaunchAgents/com.luis.weatheralert.plist and loads it)
uv run weatheralert install --print            # preview the plist first
uv run weatheralert install                    # add --menubar for the menu-bar app (see below)
```

**Menu-bar app (optional).** This is a read-only viewer for the same state. The icon shows the current level: 🌤 calm, ⚡ warning, ⛈️ severe, a `!` suffix when a source is failing, and 💤 when the agent hasn't run for 15 min. Its menu lists current alerts, problems, each source's reading, nearby DMH stations, and the last 10 alerts, plus **Verificar ahora**, **Enviar notificación de prueba**, **Abrir log** and **Abrir configuración**.

```bash
uv sync --extra menubar                       # adds rumps (PyObjC)
uv run weatheralert menubar                   # try it in the foreground
uv run weatheralert install --menubar         # poller + menu bar, both start at login
```

**Dashboard.** `uv run weatheralert dashboard` serves a local page at http://127.0.0.1:8765/ and
opens it. It shows:
- **Map:** the animated RainViewer radar (past 2 h, 10-min frames), GLM lightning flashes, the 20/50/100 km
  rings and the nearby DMH stations.
- **Lightning chart:** each flash's distance over time, so falling dots mean the storm is coming closer.
- **Station charts:** temperature, QNH, wind and rain rate over 6–48 h, with the alert thresholds
  drawn in.
- **Forecast charts:** Open-Meteo CAPE, gusts and precipitation for the next 24 h.
- **Tables:** current alerts, source health and the alert history.

The menu-bar app serves the same page in the background (**Abrir panel**), so with it running there's
nothing to start. The page reads the same state and SQLite as the menu bar and never writes. It's
stdlib `http.server` bound to 127.0.0.1, with Leaflet and Chart.js from CDNs.

**Radar coverage.** Paraguay's only weather radar (DMH, San Lorenzo) has been out of service since
2026. The map uses RainViewer's composite, built from neighbouring countries' radars: Asunción sits
just inside the west edge of its coverage (tick **cobertura del radar** to see it), so echoes over the
Chaco or west of the city may be missing or weak. The GLM lightning layer doesn't depend on radar. For
a closer look, SMN Argentina's **Resistencia** radar (~285 km SSW) and **Mosaico Norte** are on
https://www.smn.gob.ar/radar. The page links those, plus Windy and the NOAA GOES-19 southern South
America sector loops.

Polling stays in the launchd job, so alerts keep working if you quit the menu-bar app. The menu-bar agent restarts after a crash but not after **Salir**. If you use a menu-bar manager (Bartender, Ice, …), the new icon may start out hidden there.

**macOS notification permission.** terminal-notifier has to be allowed under **System Settings →
Notifications → terminal-notifier**. Until it is, it exits with status 3 ("Notifications are not
allowed for this application"), and weatheralert logs a warning and delivers through osascript
instead (shown as **Script Editor**), so alerts still arrive. If terminal-notifier isn't in the list
yet, launch it once (`open "$(brew --prefix terminal-notifier)/terminal-notifier.app"`) and look
again. Set the style to **Alerts** so severe warnings stay on screen. To skip terminal-notifier
entirely, set `method = "osascript"` under `[notify.macos]`.

## Commands

| Command | What it does |
|---|---|
| `run-once [--dry-run] [--log-file] [-v]` | One polling cycle. `--dry-run` prints alerts and never writes state, so it can't consume cooldowns |
| `status` | Last run, current reading per source, failures in a row, cooldown state, last 10 alerts, launchd status |
| `test-notify [--severity severe] [--dry-run]` | Sends a test notification through every enabled backend |
| `replay 2026-12-08T16:00 --minutes 180 --step 5` | Runs the GLM rule over a past period of archived GOES-19 data. It simulates the 5-min schedule, including cooldowns, and prints a table. Times are local unless they carry an offset or `Z` |
| `install [--interval 300] [--menubar] [--print]` / `uninstall` | Manage the launchd agents (poller, optional menu bar). `uninstall` removes both |
| `menubar` | Run the menu-bar viewer in the foreground (needs `--extra menubar`); also serves the dashboard |
| `dashboard [--port 8765] [--no-browser]` | Local web dashboard (radar, lightning, stations, charts); just opens the browser if the menu bar already serves it |
| `init-config [--force]` | Copy the sample config into place |

Config lookup order: `--config` → `$WEATHERALERT_CONFIG` → `~/Library/Application Support/weatheralert/config.toml` → built-in defaults.

## Files

| Path | Contents |
|---|---|
| `~/Library/Application Support/weatheralert/config.toml` | your config |
| `~/Library/Application Support/weatheralert/weatheralert.sqlite` | DMH EMA time series: one row per station and observation time, kept 48 h (`ema_obs`, `ema_station`) |
| `~/Library/Application Support/weatheralert/state.json` | last GLM file processed, cached nearby flashes (≤ 100 km, last ~25 min), cooldowns, source health, last 50 alerts |
| `~/Library/Logs/weatheralert/weatheralert.log` | app log (rotated, 5 × 1 MB) |
| `~/Library/Logs/weatheralert/launchd.{out,err}.log` | raw stdout/stderr from the poller agent |
| `~/Library/Logs/weatheralert/menubar.{out,err}.log` | stdout/stderr from the menu-bar agent |
| `~/Library/LaunchAgents/com.luis.weatheralert.plist` | poller agent (every 5 min, `RunAtLoad`) |
| `~/Library/LaunchAgents/com.luis.weatheralert.menubar.plist` | menu-bar agent (optional, `install --menubar`) |

## How it works

```
src/weatheralert/
  sources/openmeteo.py  hourly cape, lifted_index, gusts, precip, weather_code (next 12 h, America/Asuncion)
  sources/glm.py        unsigned S3 listing of noaa-goes19/GLM-L2-LCFA/YYYY/DDD/HH/, in-memory h5py decode,
                        haversine distance/bearing from home, rolling 10-min windows in 20/50/100 km rings
  sources/metar.py      aviationweather.gov /api/data/metar?ids=SGAS&format=json + present-weather parser
  sources/dmh.py        best-effort scrape of /avisos/ and /boletin-especial/
  sources/dmh_emas.py   DMH automatic stations (emas/data.json): selected by distance, stored in SQLite
  obsdb.py              SQLite time series (dedupe on station + obs time, 48 h retention)
  rules.py              pure functions: reading -> Evaluation(active, Alert | None), Spanish messages
  dispatch.py           cooldown, escalation, all-clear, quiet hours (pure, unit-tested)
  notify.py             terminal-notifier / osascript, ntfy (JSON publish, UTF-8 safe), Pushover
  state.py              JSON state with atomic writes
  runner.py             one cycle: sources run in parallel daemon threads with a 90 s deadline
  views.py, menubar.py  read-only view model + rumps menu-bar app
  dashboard.py/.html    local web dashboard: JSON snapshot + one Leaflet/Chart.js page
  replay.py, launchd.py, cli.py
```

- **GLM incremental download.** Each run lists only keys after the last processed one and downloads those (about 15 files / 5 min, ~300 KB each), decoding them in memory, so no temp files are written. Only flashes within 100 km are kept, as `(time, distance, bearing)`, and they're cached in state. That cache supplies the previous 10-min window for the trend. On a cold start, or after the Mac has been asleep, it looks back 20 min, which is enough to fill both windows.
- **GLM quality flags.** All flashes are used by default. Flags 1/3/5 mean "degraded" because the flash had too many events, lasted too long, or arrived out of order. Those are typically *big* flashes in intense storms. In the 8 Dec 2026 replay, filtering to flag 0 cut a cell 3 km north of the city from 13 to 3 flashes, below the threshold. Set `good_quality_only = true` to filter anyway.
- **Stale data is treated as an error.** A METAR older than 90 min, GLM data older than 10 min, or no DMH station within the radius fresher than 45 min counts as a source failure, so a blind horizon eventually produces a "source down" push.
- **Retries.** Each HTTP source retries once on 5xx or network errors before counting a failure.
- **Parallel sources with a deadline.** One unreachable host can't stall the cycle. On 9 Dec 2026 meteorologia.gov.py alternated between connection resets, TLS timeouts and DNS lookups that never answered; run one after another, the sources took ~3 min per cycle. They now run in parallel with a 5 s connect timeout (`http_connect_timeout_s`) and a run deadline (`run_deadline_s = 90`). Daemon threads are used because a hung `getaddrinfo` ignores HTTP timeouts.

### DMH automatic stations (EMAs)

These facts were checked against the live feed (Dec 2026). Several differ from what you might assume:

- **`precipitacion` is the amount for the 10-min interval** ending at the observation time, not a running total. DMH's own daily totals (`/precipitacion-automatica/data.php`) are sums of these 10-min values. Verified on 9 Dec 2026: at 12:00Z, Aeropuerto Carmelo Peral showed `5.1` while its daily total was 59.3 mm (rain 10:00–12:00Z); Fac. Ingeniería Agronómica showed `0.18` against 1.9 mm. Rain rate is computed as `max(10-min amount × 6, sum of the last 60 min)`. The first term catches short bursts; the second catches sustained rain that never peaks in a single 10-min slot.
- **Wind is in m/s** and is converted to km/h. `valor` can be the string `"Calmo"`, which is read as 0. There is no gust field.
- **QNH/QFE have an empty unit**; the values are hPa and are sanity-checked to 500–1100.
- **`tiene_datos` is `"si"`/`"no"`**, not a boolean.
- **Observations are on a 10-min grid but arrive late.** The feed is regenerated every ~3 min, but nearby stations are often 20–60 min behind, and some are dead: Fecoprod, 0.6 km from the default home point, last reported in January 2025. Only the *latest* observation per station is published, so a late batch can skip intermediate readings. The SQLite series only contains what was observed while polling.
- Stations are picked by distance (`radius_km`), and each run logs which ones were used and why the others were skipped. `max_age_minutes` defaults to 45 because nearby stations usually report 20–60 min late. If none within the radius has an observation newer than that, the run counts as a source failure, which feeds the "source down" push.

## Calibrating with `replay`

```bash
uv run weatheralert replay 2026-12-08T13:00 --minutes 420 --step 10
```

Example (8 Dec 2026, stormy afternoon, abridged):

```
local    ≤20km   ≤50km  ≤100km   prev≤50       nearest  trend                  rule / notification
16:40        0       0     606         1     51.7km O   -
16:50        0       7     486         0     24.5km O   más rayos,acercándose  WARNING NOTIFY ⚡ Tormenta a 24 km al O, acercándose — 486 rayos en 10 min
17:30        1     136     949        58     19.0km NO  más rayos,acercándose  SEVERE  NOTIFY ⚡ Rayos a 19 km (NO), acercándose — 949 rayos en 10 min
18:30       55     450     987       405      4.4km NO  más rayos              SEVERE  NOTIFY ⚡ Rayos a 4 km (NO), tormenta sobre la zona — 987 rayos
19:30       28      53     261       291      3.8km S   -                      SEVERE  NOTIFY ...
```

The warning arrived about 1.5 h before the core passed overhead. A 2.5 h replay downloads roughly 500 files (~150 MB) and takes about 20 s.

## Tests

```bash
uv run pytest
```

The tests cover:
- Every rule threshold, against recorded Open-Meteo and METAR payloads.
- METAR present-weather parsing.
- The DMH parser, against a page fixture.
- GLM decoding, with synthetic files packed like the real ones (int16 + `_Unsigned` + scale/offset).
- Incremental S3 download, using a fake S3.
- Dispatch: cooldown, escalation, all-clear, quiet hours, failed delivery retried, source down after 3 failures with the other sources still alerting, and same-key alerts (METAR + EMAs `NOW`) merged into one. A shared key gets its all-clear as long as one owning source is healthy.
- Runner: a hung source is cut off at the run deadline while the others complete.
- DMH EMAs (`tests/test_emas.py`), against a trimmed copy of the real 9 Dec 2026 feed:
  - Station selection by distance, with dead (Jan 2025), stale and future-dated observations skipped.
  - Unit handling: m/s and `"Calmo"` wind, blank pressure units.
  - SQLite dedupe and retention, and dry runs never writing the DB.
  - The rule thresholds.
  - `tests/fixtures/emas_gust_front_sequence.json`: six 10-min frames of an outflow crossing the city, run through fetch → SQLite → rules → dispatch. It asserts warning (CMN gust front) → severe (the airport triggers 10 min later, so 2 stations) → cooldown, with the exact Spanish messages.
- Menu bar (`tests/test_views.py`): the view model (alert level icon, failing-source `!`, 💤 when the agent stopped, station rows from SQLite), and the real `rumps` menu built without starting the GUI loop.
- Dashboard (`tests/test_dashboard.py`): the JSON snapshot (radius filter, time window, rain rate, flash positions from distance and bearing) and the HTTP routes on a real local server.
- `tests/test_storm_approach.py`: a synthetic storm cell tracks from 120 km W straight over Asunción. The test asserts warning → severe (escalation within cooldown) → at most hourly reminders → a single all-clear 30 min after the cell dies. It also checks that a distant or receding storm never reports "acercándose".

## Data sources and licences

- [Open-Meteo](https://open-meteo.com/) forecast API. Weather data by Open-Meteo.com, **CC BY 4.0**. Free for non-commercial use, no key needed.
- [NOAA GOES-19 GLM L2 LCFA](https://registry.opendata.aws/noaa-goes/), NOAA Open Data Dissemination on AWS (public, unsigned access).
- [aviationweather.gov Data API](https://aviationweather.gov/data/api/) (NOAA/NWS AWC). Keep the polling rate modest; every 5 min is fine.
- [DMH Paraguay EMAs feed](https://www.meteorologia.gov.py/emas/data.json), the public JSON of DMH's automatic stations. The site describes it as open for direct consumption, regenerated every ~3 min. The host is sometimes unreachable; see "Parallel sources" above.
- [DMH Paraguay avisos](https://www.meteorologia.gov.py/avisos/). This is an HTML scrape, so if the layout changes it raises an error, which counts as a source failure and is reported via "source down". It never crashes the run.

- [RainViewer](https://www.rainviewer.com/api.html) radar composite tiles (dashboard only). Free public API, attribution required, tiles up to zoom 7. Basemap: Esri World Gray Canvas (attribution required).

**Caveats.** This is a personal early-warning aid, not a replacement for official DMH warnings. GLM detection efficiency is lower for weakly electrified storms, so a storm with few flashes can still produce rain and gusts.
