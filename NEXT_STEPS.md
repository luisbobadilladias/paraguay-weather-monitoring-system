# Next steps

Live at https://paraguay-weather-monitoring-system.vercel.app (Vercel team `happy-step-labs`,
project `paraguay-weather-monitoring-system`).

## 1. Station history (Upstash Redis)

**Why:** the DMH feed only publishes the latest reading per station. History is now kept in the
server's memory (`/api/health` → `"history": "memoria"`), which is lost whenever Vercel starts a
fresh instance. Without it, the station charts stay short and gust-front detection (which compares
consecutive readings) rarely fires.

**Steps:**
1. Vercel dashboard → project → **Storage** → **Upstash for Redis** → free plan → connect it to the
   project (all environments).
2. Check that the env vars were added: `npx vercel@latest env ls` should list `KV_REST_API_URL` and
   `KV_REST_API_TOKEN` (or `UPSTASH_REDIS_REST_URL` / `UPSTASH_REDIS_REST_TOKEN`). The app accepts
   either pair.
3. Redeploy: `npx vercel@latest --prod`.
4. Verify:
   - `/api/health` returns `"history": "redis"`.
   - After ~30 min, the station charts show several points per station, and they survive a redeploy.
5. Optional: pull the env vars to test locally (`npx vercel@latest env pull .env.local`). `.env*` is
   gitignored. Note that `uvicorn` doesn't read `.env.local` by itself.

**Open question:** history only grows while someone has the page open, because nothing runs on a
schedule. If we want continuous history, add a Vercel Schedule (beta; can run every 15 min on Hobby)
that calls an endpoint to refresh the station feed. The feed is on a 10-min grid, so a 15-min schedule
would still skip some readings.

## 2. Automatic deploys from GitHub

**Why:** each change currently needs a manual `vercel --prod`.

**Steps:**
1. `npx vercel@latest git connect`, which links the project to the GitHub repo.
2. Pushes to `main` → production deploy. Pushes to other branches → preview deploys (we work on
   `main` only).
3. Verify: push a small change and check that a new deployment appears in the dashboard and the site
   updates.

**Before enabling:** the tests run locally (`uv run pytest`), not on Vercel. Consider a GitHub Action
running `uv run pytest` so a broken push is visible before it goes live.

## Smaller open items

- Check Esri basemap terms for a public site; swap to another free tile source if needed.
- `~/Library/Logs/weatheralert/` (old Mac app logs, ~556 KB) still exists; delete if not needed.
