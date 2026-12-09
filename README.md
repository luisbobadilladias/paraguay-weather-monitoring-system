# weatheralert: severe-weather alerts for Asunción

A small local Python job for macOS. Every 5 minutes (launchd) it polls free weather sources
and, when a threshold is crossed, sends a macOS notification and a push to your phone
(ntfy, optionally Pushover). There are no servers and no Docker.

| Horizon | Alert | Source | Fires when (defaults, all in `config.toml`) |
|---|---|---|---|
| Hours ahead | `RISK` "Riesgo de tormenta hoy" | Open-Meteo forecast | any hour in the next 6 h with gusts ≥ 60 km/h, **or** CAPE ≥ 1500 J/kg with WMO code ≥ 95, **or** precip ≥ 20 mm/h. Severe on hail codes (96/99) or gusts ≥ 90 km/h |
| 0–60 min | `APPROACHING` "Tormenta a 35 km al O, acercándose — 42 rayos en 10 min" | GOES-19 GLM lightning | ≥ 5 flashes within 50 km in the last 10 min **and** (count rising **or** nearest flash ≥ 5 km closer than the previous 10 min). Severe if any flash is ≤ 20 km away, or if ≥ 3 flashes are ≤ 20 km away even with no trend (storm parked overhead) |
| Now | `NOW` "Tiempo severo ahora" | METAR SGAS | TS, +RA, GS, or gust ≥ 40 kt → warning. GR, SQ, or gust ≥ 50 kt → severe. VCTS only → info |
| Official | `OFFICIAL` "DMH: aviso / boletín" | meteorologia.gov.py (scrape, off by default) | a new aviso/boletín whose text mentions Central, Asunción, or the whole country |

**Notification policy**
- The same alert type is sent at most once per 60 min, unless its severity increases.
- An "all clear" goes out once `APPROACHING`/`NOW` has been gone for 30 min. A storm that's still inside the 50 km ring, even if it isn't moving closer, counts as "not gone".
- During quiet hours, only severe alerts go through.
- After 3 failed runs in a row, a source triggers a single low-priority "source X down" push.

## Setup

```bash
# 1. Python env (uv downloads Python 3.12 if needed)
uv sync

# 2. Better macOS notifications (sound and grouping). Optional: without it, osascript is used.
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
uv run weatheralert install
```

The first time a notification is shown, macOS may ask you to allow notifications for
`terminal-notifier` (or "Script Editor" if osascript is used). Enable them in
**System Settings → Notifications**.

## Commands

| Command | What it does |
|---|---|
| `run-once [--dry-run] [--log-file] [-v]` | One polling cycle. `--dry-run` prints alerts and never writes state, so it can't consume cooldowns |
| `status` | Last run, current reading per source, failures in a row, cooldown state, last 10 alerts, launchd status |
| `test-notify [--severity severe] [--dry-run]` | Sends a test notification through every enabled backend |
| `replay 2026-12-08T16:00 --minutes 180 --step 5` | Runs the GLM rule over a past period of archived GOES-19 data. It simulates the 5-min schedule, including cooldowns, and prints a table. Times are local unless they carry an offset or `Z` |
| `install [--interval 300] [--print]` / `uninstall` | Manage the launchd agent |
| `init-config [--force]` | Copy the sample config into place |

Config lookup order: `--config` → `$WEATHERALERT_CONFIG` → `~/Library/Application Support/weatheralert/config.toml` → built-in defaults.

## Files

| Path | Contents |
|---|---|
| `~/Library/Application Support/weatheralert/config.toml` | your config |
| `~/Library/Application Support/weatheralert/state.json` | last GLM file processed, cached nearby flashes (≤ 100 km, last ~25 min), cooldowns, source health, last 50 alerts |
| `~/Library/Logs/weatheralert/weatheralert.log` | app log (rotated, 5 × 1 MB) |
| `~/Library/Logs/weatheralert/launchd.{out,err}.log` | raw stdout/stderr from launchd |

## How it works

```
src/weatheralert/
  sources/openmeteo.py  hourly cape, lifted_index, gusts, precip, weather_code (next 12 h, America/Asuncion)
  sources/glm.py        unsigned S3 listing of noaa-goes19/GLM-L2-LCFA/YYYY/DDD/HH/, in-memory h5py decode,
                        haversine distance/bearing from home, rolling 10-min windows in 20/50/100 km rings
  sources/metar.py      aviationweather.gov /api/data/metar?ids=SGAS&format=json + present-weather parser
  sources/dmh.py        best-effort scrape of /avisos/ and /boletin-especial/
  rules.py              pure functions: reading -> Evaluation(active, Alert | None), Spanish messages
  dispatch.py           cooldown, escalation, all-clear, quiet hours (pure, unit-tested)
  notify.py             terminal-notifier / osascript, ntfy (JSON publish, UTF-8 safe), Pushover
  state.py              JSON state with atomic writes
  runner.py             one cycle: every source isolated in its own try/except
  replay.py, launchd.py, cli.py
```

- **GLM incremental download.** Each run lists only keys after the last processed one and downloads those (about 15 files / 5 min, ~300 KB each), decoding them in memory, so no temp files are written. Only flashes within 100 km are kept, as `(time, distance, bearing)`, and they're cached in state. That cache supplies the previous 10-min window for the trend. On a cold start, or after the Mac has been asleep, it looks back 20 min, which is enough to fill both windows.
- **GLM quality flags.** All flashes are used by default. Flags 1/3/5 mean "degraded" because the flash had too many events, lasted too long, or arrived out of order. Those are typically *big* flashes in intense storms. In the 8 Dec 2026 replay, filtering to flag 0 cut a cell 3 km north of the city from 13 to 3 flashes, below the threshold. Set `good_quality_only = true` to filter anyway.
- **Stale data is treated as an error.** A METAR older than 90 min, or GLM data older than 10 min, counts as a source failure, so a blind horizon eventually produces a "source down" push.
- **Retries.** Each HTTP source retries once on 5xx or network errors before counting a failure.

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
- Dispatch: cooldown, escalation, all-clear, quiet hours, failed delivery retried, source down after 3 failures with the other sources still alerting.
- `tests/test_storm_approach.py`: a synthetic storm cell tracks from 120 km W straight over Asunción. The test asserts warning → severe (escalation within cooldown) → at most hourly reminders → a single all-clear 30 min after the cell dies. It also checks that a distant or receding storm never reports "acercándose".

## Data sources and licences

- [Open-Meteo](https://open-meteo.com/) forecast API. Weather data by Open-Meteo.com, **CC BY 4.0**. Free for non-commercial use, no key needed.
- [NOAA GOES-19 GLM L2 LCFA](https://registry.opendata.aws/noaa-goes/), NOAA Open Data Dissemination on AWS (public, unsigned access).
- [aviationweather.gov Data API](https://aviationweather.gov/data/api/) (NOAA/NWS AWC). Keep the polling rate modest; every 5 min is fine.
- [DMH Paraguay](https://www.meteorologia.gov.py/avisos/). This is an HTML scrape, so if the layout changes it raises an error, which counts as a source failure and is reported via "source down". It never crashes the run.

**Caveats.** This is a personal early-warning aid, not a replacement for official DMH warnings. GLM detection efficiency is lower for weakly electrified storms, so a storm with few flashes can still produce rain and gusts.
