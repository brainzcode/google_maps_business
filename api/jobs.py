"""Job registry and live event fan-out, backed by SQLite.

A :class:`Job` owns one scrape: its parameters, live counters, per-query
progress, and the set of SSE subscribers watching it. Events flow through a
single method, :meth:`Job.emit`, which mutates state, persists the durable parts
to SQLite, and fans the event out to every subscriber.

Durability model:
  * Every extracted business is INSERTed immediately, so nothing is ever lost to
    a restart, and results never accumulate in memory.
  * Per-query status is persisted on change — that record is what makes resume
    possible.
  * Counters and stats are kept in memory for cheap per-event broadcasts, and
    seeded from SQL whenever a job is loaded from disk.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from typing import Any, Optional

from api import db

logger = logging.getLogger("pindrop.jobs")

# Statuses a job never leaves. "interrupted" means the process died mid-run;
# it is terminal for streaming purposes but resumable.
_TERMINAL = {"completed", "failed", "cancelled", "interrupted"}
_RESUMABLE = {"interrupted", "failed", "cancelled"}
_QUERY_DONE = {"done", "failed"}

_LOG_CAP = 500
DEFAULT_PAGE = 300  # rows included in a snapshot frame; not a cap on the data


def _now() -> float:
    return time.time()


class Job:
    """A single scrape job and its live state."""

    def __init__(self, params: dict[str, Any], job_id: Optional[str] = None, persist: bool = True) -> None:
        self.id: str = job_id or uuid.uuid4().hex[:12]
        self.params: dict[str, Any] = params
        self.status: str = "queued"
        self.phase: str = "queued"

        if params.get("queries"):
            self.query_list: list[str] = list(params["queries"])
        else:
            self.query_list = [params.get("query", "")]
        self.is_batch: bool = len(self.query_list) > 1
        self.queries: dict[str, dict] = {
            q: {"query": q, "status": "queued", "phase": "queued", "found": 0, "extracted": 0,
                "count": 0, "succeeded": 0, "duplicates": 0, "invalid": 0, "errors": 0,
                "attempts": 0, "last_error": None}
            for q in self.query_list
        }

        per_query = int(params.get("max_results", 0) or 0)
        # max_results 0 == unlimited, so the job has no meaningful target either.
        self.target: int = per_query * len(self.query_list) if per_query > 0 else 0
        self.found = 0
        self.extracted = 0
        self.log: list[dict] = []
        self.error: Optional[str] = None

        self.created_at: float = _now()
        self.started_at: Optional[float] = None
        self.finished_at: Optional[float] = None

        self.task: Optional[asyncio.Task] = None
        self._subscribers: list[asyncio.Queue] = []

        # In-memory mirrors of SQL aggregates, for cheap per-event broadcast.
        self._count = 0
        self._with_phone = 0
        self._with_website = 0
        self._with_email = 0
        self._rating_sum = 0.0
        self._rating_n = 0

        if persist:
            db.create_job(self.id, params, self.is_batch, self.query_list, self.created_at)

    # ── reconstruction from SQLite ──────────────────────────────────────────

    @classmethod
    def from_db(cls, row: dict) -> "Job":
        params = json.loads(row["params"]) if isinstance(row["params"], str) else (row["params"] or {})
        job = cls(params, job_id=row["id"], persist=False)
        job.status = row["status"]
        job.phase = row["phase"] or row["status"]
        job.created_at = row["created_at"]
        job.started_at = row["started_at"]
        job.finished_at = row["finished_at"]
        job.error = row["error"]
        job.is_batch = bool(row["is_batch"])

        rows = db.get_queries(job.id)
        if rows:
            job.query_list = [r["query"] for r in rows]
            job.queries = {
                r["query"]: {
                    "query": r["query"], "status": r["status"], "phase": r["status"],
                    "found": r["found"], "extracted": r["extracted"], "count": r["count"],
                    "succeeded": r["succeeded"], "duplicates": r["duplicates"],
                    "invalid": r["invalid"], "errors": r["errors"],
                    "attempts": r["attempts"], "last_error": r["last_error"],
                }
                for r in rows
            }
        job._recompute()

        st = db.stats(job.id)
        job._count = st["total"]
        job._with_phone = st["with_phone"]
        job._with_website = st["with_website"]
        job._with_email = st.get("with_email", 0)
        if st["avg_rating"] is not None:
            job._rating_sum = st["avg_rating"] * max(1, st["total"])
            job._rating_n = st["total"]
        return job

    # ── subscription ────────────────────────────────────────────────────────

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue()
        self._subscribers.append(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        try:
            self._subscribers.remove(q)
        except ValueError:
            pass

    def _broadcast(self, event: dict) -> None:
        for q in list(self._subscribers):
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:  # pragma: no cover
                pass

    # ── logging ─────────────────────────────────────────────────────────────

    def _add_log(self, level: str, message: str) -> None:
        self.log.append({"ts": _now(), "level": level, "message": message})
        if len(self.log) > _LOG_CAP:
            del self.log[: len(self.log) - _LOG_CAP]

    def _recompute(self) -> None:
        self.found = sum(q["found"] for q in self.queries.values())
        self.extracted = sum(q["extracted"] for q in self.queries.values())

    # ── counters / aggregates ───────────────────────────────────────────────

    @property
    def count(self) -> int:
        return self._count

    @property
    def stats(self) -> dict:
        return {
            "total": self._count,
            "with_phone": self._with_phone,
            "with_website": self._with_website,
            "with_email": self._with_email,
            "avg_rating": round(self._rating_sum / self._rating_n, 1) if self._rating_n else None,
        }

    @property
    def queries_total(self) -> int:
        return len(self.query_list)

    @property
    def queries_done(self) -> int:
        return sum(1 for q in self.queries.values() if q["status"] in _QUERY_DONE)

    @property
    def is_terminal(self) -> bool:
        return self.status in _TERMINAL

    @property
    def is_resumable(self) -> bool:
        return self.status in _RESUMABLE and bool(db.pending_queries(self.id))

    # ── the single event entry point ─────────────────────────────────────────

    def emit(self, event: dict) -> None:
        """Apply an event to job state, persist what matters, and fan it out."""
        etype = event.get("type")
        q = event.get("query")
        qs = self.queries.get(q) if q else None

        if etype == "phase":
            phase = event.get("phase", self.phase)
            if qs is not None:
                qs["phase"] = phase
                if qs["status"] not in _QUERY_DONE:
                    qs["status"] = "running"
            # A batch's per-query phases would thrash the pill, so they collapse
            # to "scraping" — but job-level phases (network wait, enrichment) must
            # show through.
            self.phase = phase if (not self.is_batch or phase in ("waiting_network", "enriching")) else "scraping"
            total = event.get("total")
            if not self.is_batch and isinstance(total, int) and total > 0:
                self.target = total
            if event.get("message"):
                self._add_log("info", event["message"])

        elif etype == "scroll":
            if isinstance(event.get("found"), int) and qs is not None:
                qs["found"] = event["found"]
            self._recompute()

        elif etype == "item":
            if qs is not None:
                qs["extracted"] = max(qs["extracted"], int(event.get("index", qs["extracted"])))
                outcome = event.get("status")
                if outcome in ("added", "duplicate"):
                    qs["succeeded"] += 1
                if outcome == "duplicate":
                    qs["duplicates"] += 1
                elif outcome == "invalid":
                    qs["invalid"] += 1
                elif outcome == "error":
                    qs["errors"] += 1
            business = event.get("business")
            if business and event.get("status") == "added":
                # Persist first — the DB is the source of truth and dedupes, so a
                # resumed run re-scraping a query cannot double-count.
                try:
                    inserted, new_sighting = db.record_result(self.id, q, business)
                except Exception:  # pragma: no cover - never lose a scrape to I/O
                    logger.exception("failed to persist result for job %s", self.id)
                    inserted, new_sighting = True, True
                if qs is not None and new_sighting:
                    qs["count"] += 1
                if qs is not None and not inserted:
                    qs["duplicates"] += 1
                if inserted:
                    self._count += 1
                    self._tally(business)
            self._recompute()

        elif etype == "query_done":
            if qs is not None:
                # This event means one scrape attempt finished, not that the
                # orchestrator accepted the query as terminal. Empty attempts
                # may still be retried in this browser or on another proxy.
                # Only set_query_status() owns the queued/done/failed lifecycle.
                self._persist_query(q)
            self._add_log("info", event.get("message") or f'“{q}” finished — {event.get("count", 0)} businesses')

        elif etype == "email":
            # Live enrichment progress. The DB write is owned by the service
            # layer (batched); here we only advance the in-memory counter so the
            # "with email" stat ticks up live. It is reconciled from SQL at the
            # end of the pass, so a rare double-count under force= self-corrects.
            if event.get("status") == "found":
                self._with_email += 1

        elif etype == "query_status":
            state = event.get("query_state")
            if qs is not None and state:
                qs["status"] = state
                self._persist_query(q)

        elif etype == "log":
            self._add_log(event.get("level", "info"), event.get("message", ""))

        # Event payloads may contain a per-attempt ``count`` (query_done). Put
        # authoritative job aggregates last so live UI counters cannot be
        # overwritten by one query's local count.
        enriched = {
            **event,
            "job_id": self.id,
            "job_status": self.status,
            "phase": self.phase,
            "found": self.found,
            "extracted": self.extracted,
            "target": self.target,
            "count": self._count,
            "queries_done": self.queries_done,
            "queries_total": self.queries_total,
            "stats": self.stats,
        }
        self._broadcast(enriched)

    def _tally(self, business: dict) -> None:
        if business.get("phone"):
            self._with_phone += 1
        if business.get("website"):
            self._with_website += 1
        if business.get("email"):
            self._with_email += 1
        rating = business.get("rating")
        if isinstance(rating, (int, float)):
            self._rating_sum += float(rating)
            self._rating_n += 1

    def _persist_query(self, query: Optional[str]) -> None:
        if not query:
            return
        qs = self.queries.get(query)
        if not qs:
            return
        try:
            db.update_query(
                self.id, query,
                status=qs["status"], found=qs["found"],
                extracted=qs["extracted"], count=qs["count"], succeeded=qs["succeeded"],
                duplicates=qs["duplicates"], invalid=qs["invalid"], errors=qs["errors"],
                attempts=qs.get("attempts", 0), last_error=qs.get("last_error"),
            )
        except Exception:  # pragma: no cover
            logger.exception("failed to persist query state for %s", self.id)

    # ── lifecycle ─────────────────────────────────────────────────────────────

    def _set_status(self, status: str, **extra) -> None:
        self.status = status
        try:
            db.update_job(self.id, status=status, phase=self.phase, **extra)
        except Exception:  # pragma: no cover
            logger.exception("failed to persist job status for %s", self.id)

    def mark_running(self) -> None:
        self.phase = "starting"
        self.started_at = self.started_at or _now()
        self._set_status("running", started_at=self.started_at, error=None)
        self.error = None
        self.emit({"type": "status", "message": "job started"})

    def mark_completed(self) -> None:
        if self.is_terminal:
            return
        self.phase = "done"
        self.finished_at = _now()
        self._set_status("completed", finished_at=self.finished_at)
        self._add_log("success", f"done — {self._count} businesses extracted")
        self.emit({"type": "done"})

    def mark_failed(self, message: str) -> None:
        if self.is_terminal:
            return
        self.phase = "failed"
        self.error = message
        self.finished_at = _now()
        self._set_status("failed", finished_at=self.finished_at, error=message)
        self._add_log("error", message)
        self.emit({"type": "error", "message": message})

    def mark_cancelled(self) -> None:
        if self.is_terminal:
            return
        self.phase = "cancelled"
        self.finished_at = _now()
        self._set_status("cancelled", finished_at=self.finished_at)
        self._add_log("warn", "job cancelled")
        self.emit({"type": "cancelled"})

    def refresh_email_count(self) -> None:
        """Re-seed the with-email counter from SQL — the authoritative source
        after an enrichment pass, correcting any live-increment drift."""
        try:
            self._with_email = db.count_with_email(self.id)
        except Exception:  # pragma: no cover - display counter only
            logger.exception("failed to refresh email count for %s", self.id)

    def begin_enrichment(self) -> None:
        """Flip a completed job back to running for a manual enrichment pass.

        Set synchronously in the endpoint before the task starts so the SSE
        stream sees a non-terminal job and streams live progress instead of
        closing immediately.
        """
        self.started_at = self.started_at or _now()
        self._set_status("running", started_at=self.started_at, error=None)
        self.error = None
        self._add_log("info", "email enrichment started")

    def end_enrichment(self) -> None:
        """Return the job to completed after a manual enrichment pass."""
        self.phase = "done"
        self.finished_at = _now()
        self._set_status("completed", finished_at=self.finished_at)
        self.emit({"type": "done"})

    def set_query_status(
        self, query: str, state: str, *, attempt: Optional[int] = None,
        last_error: Optional[str] = None,
    ) -> None:
        qs = self.queries.get(query)
        if qs is not None:
            if attempt is not None:
                qs["attempts"] = max(qs.get("attempts", 0), attempt)
            if last_error is not None:
                qs["last_error"] = last_error
            elif state == "done":
                qs["last_error"] = None
        self.emit({"type": "query_status", "query": query, "query_state": state})

    # ── serialization ─────────────────────────────────────────────────────────

    def snapshot(self, include_results: bool = True, results_limit: Optional[int] = DEFAULT_PAGE) -> dict:
        """Serialise job state.

        ``results_limit`` bounds only what rides along in this frame — the full
        set always lives in SQLite. Pass ``0``/``None`` for everything.
        """
        snap = {
            "job_id": self.id,
            "query": self.params.get("query"),
            "is_batch": self.is_batch,
            "queries": list(self.queries.values()),
            "queries_done": self.queries_done,
            "queries_total": self.queries_total,
            "status": self.status,
            "phase": self.phase,
            "target": self.target,
            "found": self.found,
            "extracted": self.extracted,
            "count": self._count,
            "stats": self.stats,
            "resumable": self.status in _RESUMABLE,
            "error": self.error,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "params": self.params,
            "log": self.log,
        }
        if include_results:
            if results_limit and results_limit > 0:
                snap["results"] = db.latest_results(self.id, results_limit)
                snap["results_truncated"] = self._count > len(snap["results"])
            else:
                snap["results"] = db.fetch_results(self.id, limit=None)
                snap["results_truncated"] = False
        return snap


class JobStore:
    """In-memory registry of live jobs, rehydrated from SQLite on startup."""

    def __init__(self) -> None:
        self._jobs: dict[str, Job] = {}

    def create(self, params: dict[str, Any]) -> Job:
        job = Job(params)
        self._jobs[job.id] = job
        return job

    def get(self, job_id: str) -> Optional[Job]:
        job = self._jobs.get(job_id)
        if job is not None:
            return job
        row = db.get_job(job_id)
        if row is None:
            return None
        job = Job.from_db(row)
        self._jobs[job.id] = job
        return job

    def all(self, limit: int = 50) -> list[Job]:
        jobs: list[Job] = []
        for row in db.list_jobs(limit):
            live = self._jobs.get(row["id"])
            jobs.append(live if live is not None else Job.from_db(row))
        return jobs

    def load_from_disk(self) -> int:
        """Flag jobs orphaned by a process death so they can be resumed."""
        orphaned = db.mark_orphaned_running()
        if orphaned:
            logger.warning(
                "%d job(s) were interrupted by a restart and can be resumed: %s",
                len(orphaned), ", ".join(orphaned),
            )
        return len(orphaned)


store = JobStore()
