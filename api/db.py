"""SQLite persistence for pindrop.

Every job, its per-query progress, and every extracted business lives here, so a
run survives a server restart (uvicorn --reload, a crash, a reboot) and can be
resumed from exactly where it stopped.

Design notes:
  * Results are never held in memory. Counts, stats and pages come from SQL, so
    a run producing tens of thousands of rows costs nothing to display.
  * ``UNIQUE(job_id, dedup_key)`` makes inserts idempotent — resuming a job and
    re-scraping a query it had partially finished cannot create duplicates.
  * WAL mode + a lock keeps the single connection safe across the worker tasks
    sharing one event loop.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import fields
from pathlib import Path
from typing import Any, Iterable, Optional

from google_maps.models import Business

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "data"
DB_PATH = DATA_DIR / "pindrop.db"

# Business columns, straight from the model so the schema can't drift from it.
BUSINESS_COLUMNS = [f.name for f in fields(Business)]

_conn: Optional[sqlite3.Connection] = None
_lock = threading.Lock()

_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS jobs (
    id          TEXT PRIMARY KEY,
    params      TEXT NOT NULL,
    status      TEXT NOT NULL,
    phase       TEXT,
    is_batch    INTEGER NOT NULL DEFAULT 0,
    created_at  REAL NOT NULL,
    started_at  REAL,
    finished_at REAL,
    error       TEXT
);

CREATE TABLE IF NOT EXISTS job_queries (
    job_id    TEXT NOT NULL,
    query     TEXT NOT NULL,
    position  INTEGER NOT NULL DEFAULT 0,
    status    TEXT NOT NULL DEFAULT 'queued',
    found     INTEGER NOT NULL DEFAULT 0,
    extracted INTEGER NOT NULL DEFAULT 0,
    count     INTEGER NOT NULL DEFAULT 0,
    succeeded INTEGER NOT NULL DEFAULT 0,
    duplicates INTEGER NOT NULL DEFAULT 0,
    invalid   INTEGER NOT NULL DEFAULT 0,
    errors    INTEGER NOT NULL DEFAULT 0,
    attempts  INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    PRIMARY KEY (job_id, query)
);

CREATE TABLE IF NOT EXISTS results (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id     TEXT NOT NULL,
    query      TEXT,
    dedup_key  TEXT NOT NULL,
    {", ".join(f"{c} TEXT" if c not in ("rating", "reviews", "latitude", "longitude") else
               (f"{c} REAL" if c != "reviews" else f"{c} INTEGER") for c in BUSINESS_COLUMNS)}
);

CREATE TABLE IF NOT EXISTS result_queries (
    job_id     TEXT NOT NULL,
    result_id  INTEGER NOT NULL,
    query      TEXT NOT NULL,
    first_seen_at REAL NOT NULL,
    PRIMARY KEY (job_id, result_id, query),
    FOREIGN KEY (result_id) REFERENCES results(id) ON DELETE CASCADE
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_results_dedup ON results(job_id, dedup_key);
CREATE INDEX IF NOT EXISTS idx_results_job ON results(job_id, id);
CREATE INDEX IF NOT EXISTS idx_result_queries_job_query ON result_queries(job_id, query);
CREATE INDEX IF NOT EXISTS idx_jobs_created ON jobs(created_at DESC);
"""


def connect() -> sqlite3.Connection:
    """Return the shared connection, creating the schema on first use."""
    global _conn
    if _conn is None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        _conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
        _conn.row_factory = sqlite3.Row
        _conn.execute("PRAGMA journal_mode=WAL")     # concurrent reads while writing
        _conn.execute("PRAGMA synchronous=NORMAL")   # durable enough, much faster
        _conn.executescript(_SCHEMA)
        # Additive migrations for databases created before outcome counters and
        # per-query sightings were introduced.
        existing = {r["name"] for r in _conn.execute("PRAGMA table_info(job_queries)")}
        integer_migrations = ("succeeded", "duplicates", "invalid", "errors", "attempts")
        for name in integer_migrations:
            if name not in existing:
                _conn.execute(
                    f"ALTER TABLE job_queries ADD COLUMN {name} INTEGER NOT NULL DEFAULT 0"
                )
        if "last_error" not in existing:
            _conn.execute("ALTER TABLE job_queries ADD COLUMN last_error TEXT")
        # Email-enrichment columns for databases created before the feature. The
        # results schema above already includes them for fresh databases (it is
        # generated from the Business model), so this only backfills old files.
        existing_results = {r["name"] for r in _conn.execute("PRAGMA table_info(results)")}
        for name in ("emails_all", "email_source_url"):
            if name not in existing_results:
                _conn.execute(f"ALTER TABLE results ADD COLUMN {name} TEXT")
        # Older rows only retain the first query that found each result. Preserve
        # that known association; future runs record every query association.
        _conn.execute(
            """INSERT OR IGNORE INTO result_queries (job_id, result_id, query, first_seen_at)
               SELECT job_id, id, query, ? FROM results
               WHERE query IS NOT NULL AND query != ''""",
            (time.time(),),
        )
        _conn.commit()
    return _conn


def close() -> None:
    global _conn
    with _lock:
        if _conn is not None:
            _conn.close()
            _conn = None


# ── jobs ─────────────────────────────────────────────────────────────────────

def create_job(job_id: str, params: dict, is_batch: bool, queries: Iterable[str], created_at: float) -> None:
    with _lock:
        c = connect()
        c.execute(
            "INSERT OR REPLACE INTO jobs (id, params, status, phase, is_batch, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (job_id, json.dumps(params), "queued", "queued", int(is_batch), created_at),
        )
        c.executemany(
            "INSERT OR IGNORE INTO job_queries (job_id, query, position) VALUES (?,?,?)",
            [(job_id, q, i) for i, q in enumerate(queries)],
        )
        c.commit()


def update_job(job_id: str, **fields_) -> None:
    if not fields_:
        return
    cols = ", ".join(f"{k}=?" for k in fields_)
    with _lock:
        c = connect()
        c.execute(f"UPDATE jobs SET {cols} WHERE id=?", (*fields_.values(), job_id))
        c.commit()


def get_job(job_id: str) -> Optional[dict]:
    with _lock:
        row = connect().execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    return dict(row) if row else None


def list_jobs(limit: int = 50) -> list[dict]:
    with _lock:
        rows = connect().execute(
            "SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?", (limit,)
        ).fetchall()
    return [dict(r) for r in rows]


def mark_orphaned_running(new_status: str = "interrupted") -> list[str]:
    """A job still marked running at startup died with the previous process."""
    with _lock:
        c = connect()
        ids = [r["id"] for r in c.execute("SELECT id FROM jobs WHERE status IN ('running','queued')").fetchall()]
        if ids:
            c.execute(
                f"UPDATE jobs SET status=? WHERE id IN ({','.join('?' * len(ids))})",
                (new_status, *ids),
            )
            c.execute(
                f"UPDATE job_queries SET status='queued' WHERE status='running' AND job_id IN ({','.join('?' * len(ids))})",
                tuple(ids),
            )
            c.commit()
    return ids


# ── per-query progress ───────────────────────────────────────────────────────

def get_queries(job_id: str) -> list[dict]:
    with _lock:
        rows = connect().execute(
            "SELECT query, status, found, extracted, count, succeeded, duplicates, invalid, errors, attempts, last_error FROM job_queries "
            "WHERE job_id=? ORDER BY position", (job_id,)
        ).fetchall()
    return [dict(r) for r in rows]


def update_query(job_id: str, query: str, **fields_) -> None:
    if not fields_:
        return
    cols = ", ".join(f"{k}=?" for k in fields_)
    with _lock:
        c = connect()
        c.execute(
            f"UPDATE job_queries SET {cols} WHERE job_id=? AND query=?",
            (*fields_.values(), job_id, query),
        )
        c.commit()


def pending_queries(job_id: str) -> list[str]:
    """Queries still to do — the basis of resume."""
    with _lock:
        rows = connect().execute(
            "SELECT query FROM job_queries WHERE job_id=? AND status != 'done' ORDER BY position",
            (job_id,),
        ).fetchall()
    return [r["query"] for r in rows]


# ── results ──────────────────────────────────────────────────────────────────

def record_result(job_id: str, query: Optional[str], business: dict) -> tuple[bool, bool]:
    """Store a canonical business and its query sighting.

    Returns ``(new_business, new_sighting)``. A business remains unique within
    a job, while ``result_queries`` retains every query where it appeared.
    """
    key = (business.get("url") or "").split("?")[0] or f"{business.get('name','')}|{business.get('address','')}"
    cols = ["job_id", "query", "dedup_key"] + BUSINESS_COLUMNS
    vals = [job_id, query, key] + [business.get(c) for c in BUSINESS_COLUMNS]
    with _lock:
        c = connect()
        cur = c.execute(
            f"INSERT OR IGNORE INTO results ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
            vals,
        )
        new_business = cur.rowcount > 0
        result_id = cur.lastrowid if new_business else c.execute(
            "SELECT id FROM results WHERE job_id=? AND dedup_key=?", (job_id, key)
        ).fetchone()["id"]
        new_sighting = False
        if query:
            sighting = c.execute(
                "INSERT OR IGNORE INTO result_queries (job_id, result_id, query, first_seen_at) VALUES (?,?,?,?)",
                (job_id, result_id, query, time.time()),
            )
            new_sighting = sighting.rowcount > 0
        c.commit()
    return new_business, new_sighting


def add_result(job_id: str, query: Optional[str], business: dict) -> bool:
    """Backward-compatible canonical insert helper."""
    return record_result(job_id, query, business)[0]


def count_query_sightings(job_id: str) -> int:
    with _lock:
        return connect().execute(
            "SELECT COUNT(*) AS n FROM result_queries WHERE job_id=?", (job_id,)
        ).fetchone()["n"]


def count_results(job_id: str) -> int:
    with _lock:
        return connect().execute(
            "SELECT COUNT(*) AS n FROM results WHERE job_id=?", (job_id,)
        ).fetchone()["n"]


def stats(job_id: str) -> dict:
    with _lock:
        row = connect().execute(
            """SELECT COUNT(*) AS total,
                      SUM(CASE WHEN phone   IS NOT NULL AND phone   != '' THEN 1 ELSE 0 END) AS with_phone,
                      SUM(CASE WHEN website IS NOT NULL AND website != '' THEN 1 ELSE 0 END) AS with_website,
                      SUM(CASE WHEN email   IS NOT NULL AND email   != '' THEN 1 ELSE 0 END) AS with_email,
                      AVG(rating) AS avg_rating
               FROM results WHERE job_id=?""",
            (job_id,),
        ).fetchone()
    avg = row["avg_rating"]
    return {
        "total": row["total"] or 0,
        "with_phone": row["with_phone"] or 0,
        "with_website": row["with_website"] or 0,
        "with_email": row["with_email"] or 0,
        "avg_rating": round(avg, 1) if avg is not None else None,
    }


# ── email enrichment ─────────────────────────────────────────────────────────

def websites_to_enrich(job_id: str, include_have_email: bool = False) -> list[dict]:
    """Rows with a website that still need an email (or all, if forcing).

    Returns minimal dicts — ``id``, ``website``, ``email`` — in insertion order.
    """
    sql = (
        "SELECT id, website, email FROM results "
        "WHERE job_id=? AND website IS NOT NULL AND website != ''"
    )
    if not include_have_email:
        sql += " AND (email IS NULL OR email = '')"
    sql += " ORDER BY id"
    with _lock:
        rows = connect().execute(sql, (job_id,)).fetchall()
    return [dict(r) for r in rows]


def set_result_email(
    job_id: str, result_id: int, email: str,
    emails_all: str = "", source_url: str = "",
) -> None:
    """Write an enriched email back onto one result row."""
    with _lock:
        c = connect()
        c.execute(
            "UPDATE results SET email=?, emails_all=?, email_source_url=? WHERE id=? AND job_id=?",
            (email, emails_all, source_url, result_id, job_id),
        )
        c.commit()


def set_result_emails(job_id: str, updates: list[tuple[int, str, str, str]]) -> int:
    """Batch-write enriched emails in a single transaction.

    ``updates`` is a list of ``(result_id, email, emails_all, source_url)``.
    Returns the number of rows written. One commit for the whole batch keeps the
    wide enrichment pass off the per-row commit path.
    """
    if not updates:
        return 0
    with _lock:
        c = connect()
        c.executemany(
            "UPDATE results SET email=?, emails_all=?, email_source_url=? WHERE id=? AND job_id=?",
            [(email, allm, src, rid, job_id) for (rid, email, allm, src) in updates],
        )
        c.commit()
    return len(updates)


def count_with_email(job_id: str) -> int:
    with _lock:
        return connect().execute(
            "SELECT COUNT(*) AS n FROM results WHERE job_id=? AND email IS NOT NULL AND email != ''",
            (job_id,),
        ).fetchone()["n"]


def fetch_results(job_id: str, limit: Optional[int] = None, offset: int = 0) -> list[dict]:
    """Page through results. ``limit=None`` (or <= 0) returns everything."""
    sql = f"SELECT query, {','.join(BUSINESS_COLUMNS)} FROM results WHERE job_id=? ORDER BY id"
    args: list[Any] = [job_id]
    if limit is not None and limit > 0:
        sql += " LIMIT ? OFFSET ?"
        args += [limit, offset]
    elif offset:
        sql += " LIMIT -1 OFFSET ?"
        args.append(offset)
    with _lock:
        rows = connect().execute(sql, args).fetchall()
    return [dict(r) for r in rows]


def latest_results(job_id: str, limit: int) -> list[dict]:
    """The most recent ``limit`` rows, in insertion order."""
    with _lock:
        rows = connect().execute(
            f"SELECT query, {','.join(BUSINESS_COLUMNS)} FROM results "
            "WHERE job_id=? ORDER BY id DESC LIMIT ?",
            (job_id, max(0, limit)),
        ).fetchall()
    return [dict(r) for r in reversed(rows)]


def delete_job(job_id: str) -> None:
    with _lock:
        c = connect()
        c.execute("DELETE FROM result_queries WHERE job_id=?", (job_id,))
        c.execute("DELETE FROM results WHERE job_id=?", (job_id,))
        c.execute("DELETE FROM job_queries WHERE job_id=?", (job_id,))
        c.execute("DELETE FROM jobs WHERE id=?", (job_id,))
        c.commit()
