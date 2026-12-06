# pindrop — Google Maps scraper API + web UI

A FastAPI wrapper around the `google_maps` scraper, plus a vanilla HTML/CSS/JS
frontend. Start a scrape from the browser and watch businesses stream in live.

```
┌────────────┐   POST /api/scrape    ┌──────────────┐   on_event    ┌──────────────┐
│  web UI    │ ────────────────────▶ │  FastAPI job │ ────────────▶ │ google_maps  │
│ (EventSrc) │ ◀──────────────────── │  + pub/sub   │ ◀──────────── │  scraper     │
└────────────┘   SSE /jobs/{id}/stream└──────────────┘   results     └──────────────┘
```

## Run

Everything is already importable from the repo root. From
`google_maps_business/`:

```bash
# one-time (only if not already installed):
#   /Users/sam/miniconda3/bin/pip install -r api/requirements.txt
#   /Users/sam/miniconda3/bin/python -m playwright install chromium

/Users/sam/miniconda3/bin/python -m api.app          # serves on port 4000
# or: /Users/sam/miniconda3/bin/python -m uvicorn api.app:app --reload --port 4000
```

Then open <http://localhost:4000>.

> Port 4000 is the default. Avoid 5000 and 7000 on macOS — the AirPlay Receiver
> squats on both and answers with a `403 Forbidden` (from `AirTunes`) whenever
> the dev server is momentarily down, which is easy to mistake for an app bug.

> The scraper drives a real Chromium browser. Runs are visible in headless mode
> by default; uncheck **run headless** in options to watch it work.

## Endpoints

| Method | Path | Purpose |
| ------ | ---- | ------- |
| `POST` | `/api/scrape` | Start a single-query job. Body: `{query, max_results?, zoom?, center?, lang?, headless?, proxy?}`. Returns `{job_id, status}`. |
| `POST` | `/api/scrape/batch` | Start a batch — a pool of workers, one browser per proxy, draining a shared query queue. Body: `{queries: [...], proxies: [...], max_results?, zoom?, center?, lang?, headless?, query_delay_min?, query_delay_max?, max_query_attempts?, retry_cooldown_sec?}`. Needs **at least one proxy** (any number of queries). |
| `GET`  | `/api/jobs` | List jobs (no results payload). |
| `GET`  | `/api/jobs/{id}` | Full job snapshot including results. |
| `GET`  | `/api/jobs/{id}/stream` | **SSE** live stream: `snapshot`, then `message` events, then `end`. |
| `GET`  | `/api/jobs/{id}/results?limit=&offset=` | Results as JSON, straight from SQLite. `limit=0` (default) returns everything. |
| `GET`  | `/api/jobs/{id}/export?format=csv\|xlsx\|json` | Download results to the browser. |
| `POST` | `/api/jobs/{id}/save?format=all\|csv\|xlsx\|json` | Save results to the app's `data/` folder on disk (`all` writes csv+xlsx+json). Returns the written paths. |
| `POST` | `/api/jobs/{id}/resume` | Continue an interrupted/failed batch from exactly where it stopped. |
| `DELETE` | `/api/jobs/{id}` | Delete a run and all its results from the database. |
| `POST` | `/api/jobs/{id}/cancel` | Cancel a running job. |
| `GET`  | `/api/health` | Liveness. |

Interactive docs at `/docs`.

## Live event shape

Every SSE `message` frame carries the event plus a rolling snapshot of the
counters, so a single frame is enough to render progress:

```json
{
  "type": "item",
  "status": "added",
  "index": 12,
  "total": 50,
  "business": { "name": "...", "phone": "...", "rating": 4.6, "...": "..." },
  "job_id": "a1b2c3d4e5f6",
  "status": "running",
  "phase": "extracting",
  "found": 63,
  "extracted": 12,
  "target": 50,
  "count": 11
}
```

`type` is one of `status`, `phase`, `scroll`, `item`, `query_done`,
`query_status`, `log`, `done`, `error`, `cancelled`. In batch mode every event
also carries a `query` field so the UI can attribute progress to the right query
and tag each result row.

## Batch mode

The **batch** tab runs several queries at once, one stealth browser each, each
pinned to its own proxy. Parallel requests from a single IP get blocked almost
immediately, so the API requires **at least one proxy**. Workers scale to the
pool automatically — 5 proxies and 1000 queries run 5-wide (~200 queries per
IP), mirroring the CLI's `--concurrency` rule. Each worker holds one browser for
its whole life, paces itself between queries (`query_delay_min/max`, default
15–45s), and retires after 3 consecutive blocks. Blocked queries are requeued
into a later pass after a cooldown so they land on a rested proxy. Results
aggregate into one table/export with a leading `query` column.

## Persistence, restart survival and resume

Everything lives in **SQLite** (`data/pindrop.db`, WAL mode) — jobs, per-query
progress, and every extracted business. Results are never held in memory:
counts, stats and pages come from SQL, so a run producing tens of thousands of
rows costs nothing to display.

* A run killed mid-flight (a `--reload` restart, a crash, a reboot) is swept to
  **`interrupted`** on the next startup and can be resumed from the UI.
* `POST /api/jobs/{id}/resume` re-runs only the queries not yet `done`.
* `UNIQUE(job_id, dedup_key)` makes inserts idempotent, so resuming can never
  duplicate a business.
* The **runs** tab lists every stored run — open, watch, resume, export
  (csv/xlsx/json) or delete, all from the browser.

> Long runs should **not** use `uvicorn --reload`: any file save restarts the
> worker and kills the in-flight scrape. Resume will recover it, but plain
> `uvicorn api.app:app --port 4000` (no `--reload`) avoids the interruption
> entirely.

## Result limits

`max_results` is per query. **`0` means unlimited** — scroll until Google
reports the end of the list. There is no upper cap.

## How it connects to the scraper

The scraper's `scrape_query()` / `scroll_listings()` gained an optional
`on_event` callback (default `None`, so the CLI and tests are unchanged). The
API passes `Job.emit` as that callback, turning each extraction step into a live
event. Nothing else in the `google_maps` package was modified.
