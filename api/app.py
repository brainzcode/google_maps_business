"""pindrop — FastAPI service wrapping the Google Maps business scraper.

Run locally with:

    python -m api.app                          # serves on http://localhost:4000
    # or: uvicorn api.app:app --reload --port 4000

Then open http://localhost:4000 for the web UI.

Port 4000 is the default because macOS's AirPlay Receiver squats on 5000 and
7000 — hitting those while the dev server is momentarily down (e.g. a --reload
restart) returns a confusing 403 from AirTunes rather than a clean refusal.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path

from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles
from sse_starlette.sse import EventSourceResponse

from google_maps.utils import clean_filename

from contextlib import asynccontextmanager

from api import db
from api.jobs import Job, store
from api.schemas import BatchScrapeRequest, ScrapeAccepted, ScrapeRequest
from api.service import (
    DATA_DIR, results_to_bytes, run_batch_job, run_job,
    run_manual_enrichment, save_results,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("pindrop.api")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = PROJECT_ROOT / "web"

@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Open the database and flag any run orphaned by the previous process."""
    db.connect()
    orphaned = store.load_from_disk()
    if orphaned:
        logger.warning("%d interrupted run(s) can be resumed from the UI", orphaned)
    yield
    db.close()


app = FastAPI(
    title="pindrop", version="1.0.0",
    description="Google Maps business scraper API",
    lifespan=lifespan,
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

api = APIRouter(prefix="/api")


def _reap(task: asyncio.Task) -> None:
    """Consume a finished job task's result so asyncio stays quiet."""
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:  # pragma: no cover - run_job handles its own errors
        logger.error("job task ended with error: %s", exc)


@api.get("/health")
async def health() -> dict:
    return {"status": "ok", "jobs": len(store.all())}


@api.post("/scrape", response_model=ScrapeAccepted, status_code=202)
async def start_scrape(req: ScrapeRequest) -> ScrapeAccepted:
    """Kick off a scrape and return a job id to stream against."""
    job = store.create(req.model_dump())
    job.task = asyncio.create_task(run_job(job))
    job.task.add_done_callback(_reap)
    logger.info("started job %s for query %r", job.id, req.query)
    return ScrapeAccepted(job_id=job.id, status=job.status)


@api.post("/scrape/batch", response_model=ScrapeAccepted, status_code=202)
async def start_batch(req: BatchScrapeRequest) -> ScrapeAccepted:
    """Kick off a parallel batch — one browser per query, one proxy per query."""
    job = store.create(req.model_dump())
    job.task = asyncio.create_task(run_batch_job(job))
    job.task.add_done_callback(_reap)
    logger.info("started batch job %s for %d queries", job.id, len(req.queries))
    return ScrapeAccepted(job_id=job.id, status=job.status)


@api.get("/jobs")
async def list_jobs() -> dict:
    return {"jobs": [j.snapshot(include_results=False) for j in store.all()]}


def _require_job(job_id: str) -> Job:
    job = store.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="job not found")
    return job


@api.get("/jobs/{job_id}")
async def get_job(job_id: str) -> dict:
    return _require_job(job_id).snapshot()


@api.get("/jobs/{job_id}/results")
async def get_results(job_id: str, limit: int = 0, offset: int = 0) -> dict:
    """Page through a job's results. ``limit=0`` (the default) means unlimited."""
    job = _require_job(job_id)
    rows = db.fetch_results(job.id, limit=limit or None, offset=max(0, offset))
    return {
        "job_id": job.id,
        "count": db.count_results(job.id),   # true total, regardless of paging
        "offset": offset,
        "limit": limit,
        "results": rows,
    }


@api.post("/jobs/{job_id}/resume", response_model=ScrapeAccepted, status_code=202)
async def resume_job(job_id: str) -> ScrapeAccepted:
    """Continue an interrupted/failed run from exactly where it stopped."""
    job = _require_job(job_id)
    if job.status == "running":
        raise HTTPException(status_code=409, detail="job is already running")
    if not job.is_batch:
        raise HTTPException(status_code=400, detail="only batch runs can be resumed")

    pending = db.pending_queries(job.id)
    if not pending:
        raise HTTPException(status_code=409, detail="nothing left to resume — every query completed")

    job.task = asyncio.create_task(run_batch_job(job))
    job.task.add_done_callback(_reap)
    logger.info("resumed job %s with %d queries remaining", job.id, len(pending))
    return ScrapeAccepted(job_id=job.id, status="running")


@api.post("/jobs/{job_id}/enrich", response_model=ScrapeAccepted, status_code=202)
async def enrich_job_emails(job_id: str, force: bool = False) -> ScrapeAccepted:
    """Find contact emails for a finished job's businesses from their websites.

    Runs as a background pass and streams ``email`` progress over the job's
    existing SSE stream. ``force=true`` re-checks businesses that already have an
    email. Rejected while a scrape is still running.
    """
    job = _require_job(job_id)
    if job.status == "running":
        raise HTTPException(status_code=409, detail="a run is already in progress for this job")
    if db.count_results(job.id) == 0:
        raise HTTPException(status_code=409, detail="no results to enrich yet")

    # Flip to running synchronously so the SSE stream sees a live job and does
    # not close on connect, then start the pass.
    job.begin_enrichment()
    job.task = asyncio.create_task(run_manual_enrichment(job, force))
    job.task.add_done_callback(_reap)
    logger.info("started email enrichment for job %s (force=%s)", job.id, force)
    return ScrapeAccepted(job_id=job.id, status="enriching")


@api.delete("/jobs/{job_id}")
async def delete_job(job_id: str) -> dict:
    """Remove a run and all of its results from the database."""
    job = _require_job(job_id)
    if job.status == "running":
        raise HTTPException(status_code=409, detail="cancel the run before deleting it")
    removed = db.count_results(job.id)
    db.delete_job(job.id)
    store._jobs.pop(job.id, None)
    logger.info("deleted job %s (%d results)", job_id, removed)
    return {"job_id": job_id, "deleted": True, "results_removed": removed}


@api.post("/jobs/{job_id}/cancel")
async def cancel_job(job_id: str) -> dict:
    job = _require_job(job_id)
    if job.is_terminal:
        return {"job_id": job.id, "status": job.status}
    if job.task is not None:
        job.task.cancel()
    return {"job_id": job.id, "status": "cancelling"}


@api.get("/jobs/{job_id}/export")
async def export_job(job_id: str, format: str = "csv") -> Response:
    fmt = format.lower()
    if fmt not in {"csv", "json", "xlsx"}:
        raise HTTPException(status_code=400, detail="format must be csv, json, or xlsx")
    job = _require_job(job_id)
    rows = db.fetch_results(job.id, limit=None)
    if not rows:
        raise HTTPException(status_code=409, detail="no results to export yet")

    payload, media_type, ext = results_to_bytes(rows, fmt)
    fname = f"pindrop_{clean_filename(job.params.get('query', 'results'))}.{ext}"
    return Response(
        content=payload,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


def _job_basename(job: Job) -> str:
    """A timestamped, filesystem-safe base name for a job's saved files."""
    ts = time.strftime("%Y%m%d-%H%M%S")
    if job.is_batch:
        base = f"gmaps_batch_{len(job.query_list)}q"
    else:
        base = f"gmaps_{job.query_list[0] or 'results'}"
    return f"{clean_filename(base)}_{ts}"


@api.post("/jobs/{job_id}/save")
async def save_job(job_id: str, format: str = "all") -> dict:
    """Save a job's results to the app's data/ folder on disk."""
    fmt = format.lower()
    if fmt not in {"all", "csv", "json", "xlsx"}:
        raise HTTPException(status_code=400, detail="format must be all, csv, json, or xlsx")
    job = _require_job(job_id)
    rows = db.fetch_results(job.id, limit=None)
    if not rows:
        raise HTTPException(status_code=409, detail="no results to save yet")

    basename = _job_basename(job)
    paths = save_results(rows, basename, fmt)
    saved = [str(p.relative_to(PROJECT_ROOT)) for p in paths]
    logger.info("saved %d results for job %s -> %s", len(rows), job.id, saved)
    return {
        "job_id": job.id,
        "dir": str(DATA_DIR.relative_to(PROJECT_ROOT)),
        "basename": basename,
        "saved": saved,
        "count": len(rows),
    }


@api.get("/jobs/{job_id}/stream")
async def stream_job(job_id: str, request: Request) -> EventSourceResponse:
    """Server-sent events: a full snapshot, then live progress until terminal."""
    job = _require_job(job_id)

    async def event_gen():
        queue = job.subscribe()
        try:
            # Frame 0: everything the client needs to render the current state.
            yield {"event": "snapshot", "data": json.dumps(job.snapshot())}
            if job.is_terminal:
                yield {"event": "end", "data": json.dumps({"status": job.status})}
                return

            while True:
                if await request.is_disconnected():
                    break
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15.0)
                except asyncio.TimeoutError:
                    # Heartbeat keeps intermediaries from closing an idle stream.
                    yield {"event": "ping", "data": "{}"}
                    continue

                yield {"event": "message", "data": json.dumps(event)}

                if event.get("type") in {"done", "error", "cancelled"}:
                    yield {"event": "end", "data": json.dumps({"status": job.status})}
                    break
        finally:
            job.unsubscribe(queue)

    return EventSourceResponse(event_gen())


app.include_router(api)

# The web UI is served from the repo's ``web/`` directory at the root path. This
# mount is registered last so the ``/api`` routes above always take precedence.
if WEB_DIR.is_dir():
    app.mount("/", StaticFiles(directory=str(WEB_DIR), html=True), name="web")
else:  # pragma: no cover - only when the frontend is missing
    logger.warning("web directory not found at %s — UI will not be served", WEB_DIR)


if __name__ == "__main__":  # pragma: no cover - convenience runner
    import os

    import uvicorn

    # Bind IPv4 loopback; ``localhost`` still resolves here because nothing else
    # answers on IPv6 ``[::1]:4000``. Override the port with PORT=… if needed.
    port = int(os.environ.get("PORT", "4000"))
    uvicorn.run("api.app:app", host="127.0.0.1", port=port, reload=True)
