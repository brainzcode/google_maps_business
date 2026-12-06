"""Orchestration that drives the ``google_maps`` package for one API job.

This is the bridge between the HTTP/job layer and the existing async scraper. It
builds a :class:`ScraperConfig` from request params, launches the stealth
browser, loads Google Maps, and runs a single query — forwarding every scraper
progress event into the job's live event stream.
"""

from __future__ import annotations

import asyncio
import io
import logging
import urllib.request
from dataclasses import fields
from pathlib import Path
from typing import Any, Optional

from google_maps.browser import launch
from google_maps.config import ScraperConfig
from google_maps.email_enrich import (
    DEFAULT_CONCURRENCY, DEFAULT_MAX_PAGES,
    BrowserFetcher, Fetcher, HttpFetcher, SiteEmailResult, enrich_rows,
)
from google_maps.main import _load_maps
from google_maps.models import Business
from google_maps.proxy import Proxy, parse_proxy_string
from google_maps.scraper import (
    SEARCHBOX, BlockDetected, ListingExtractionError, QueryLoadError,
    clear_search, scrape_query,
)
from google_maps.utils import build_maps_url, human_delay

from api import db
from api.jobs import Job

logger = logging.getLogger("pindrop.service")

# Canonical column order for exports, taken straight from the Business model.
_COLUMNS = [f.name for f in fields(Business)]

# The "save" button writes here — the project's data/ folder, alongside the app
# (google_maps_business/data/). service.py lives in api/, so parent.parent is the
# project root.
DATA_DIR = Path(__file__).resolve().parent.parent / "data"


def _build_config(params: dict[str, Any]) -> ScraperConfig:
    # ``query`` on the config is unused by the API path (each query is passed to
    # scrape_query explicitly), but a valid value keeps the dataclass happy for
    # both single and batch jobs.
    query = params.get("query") or (params.get("queries") or [""])[0]
    # Pacing is optional; fall back to the ScraperConfig defaults.
    extra: dict[str, Any] = {}
    for key in ("query_delay_min", "query_delay_max", "max_query_attempts"):
        if params.get(key) is not None:
            extra[key] = int(params[key])
    if params.get("retry_cooldown_sec") is not None:
        extra["retry_pass_cooldown_sec"] = float(params["retry_cooldown_sec"])
    return ScraperConfig(
        **extra,
        query=query,
        max_results=int(params.get("max_results", 50)),
        output_format="json",
        center=params.get("center"),
        zoom=int(params.get("zoom", 14)),
        headless=bool(params.get("headless", True)),
        locale=params.get("lang", "en"),
        proxy=params.get("proxy"),
    )


def _resolve_proxy(params: dict[str, Any]) -> Optional[Proxy]:
    raw = params.get("proxy")
    if not raw:
        return None
    return parse_proxy_string(raw)


async def run_job(job: Job) -> None:
    """Run a scrape end-to-end, publishing live events onto the job.

    Never raises for scrape failures — every outcome is recorded on the job as a
    terminal status. Only :class:`asyncio.CancelledError` propagates (after
    cleanup) so the event loop can finish tearing the task down.
    """
    config = _build_config(job.params)

    pw = browser = context = page = None
    try:
        job.mark_running()

        try:
            proxy = _resolve_proxy(job.params)
        except ValueError as e:
            job.mark_failed(f"invalid proxy: {e}")
            return

        while True:
            if not await _internet_available():
                await _wait_for_internet(job, 1)
            job.emit({"type": "log", "level": "info", "message": "launching stealth browser"})
            try:
                pw, browser, context = await launch(config, proxy=proxy)
                break
            except Exception as e:
                if _looks_like_network_error(e) and not await _internet_available():
                    await _wait_for_internet(job, 1)
                    continue
                raise
        page = await context.new_page()

        job.emit({"type": "phase", "phase": "loading", "message": "loading google maps"})
        while True:
            try:
                ready = await _load_maps(page, config)
            except BlockDetected:
                job.mark_failed("google blocked the initial load — try again shortly or route through a proxy")
                return
            if ready or await _internet_available():
                break
            await _wait_for_internet(job, 1)

        if not ready:
            job.mark_failed("google maps did not finish loading (search box never appeared)")
            return

        # Tag every scraper event with the query so the job attributes progress
        # correctly (the same code path serves batch jobs, where it matters).
        query = config.query

        def on_event(ev: dict) -> None:
            job.emit({**ev, "query": query})

        while True:
            try:
                await asyncio.wait_for(
                    scrape_query(page, query, config, on_event=on_event),
                    timeout=_QUERY_WATCHDOG_SEC,
                )
                break
            except BlockDetected:
                job.mark_failed("google served a captcha / unusual-traffic page — slow down or use a proxy")
                return
            except Exception as e:
                may_be_outage = _looks_like_network_error(e) or isinstance(e, ListingExtractionError)
                if may_be_outage and not await _internet_available():
                    job.set_query_status(query, "waiting_network", last_error=f"internet interruption: {e}")
                    await _wait_for_internet(job, 1)
                    while True:
                        try:
                            await page.goto(
                                build_maps_url(config.center, config.zoom),
                                timeout=config.timeout_ms,
                                wait_until="domcontentloaded",
                            )
                            break
                        except Exception as recovery_error:
                            if _looks_like_network_error(recovery_error) and not await _internet_available():
                                await _wait_for_internet(job, 1)
                                continue
                            raise
                    continue
                raise

        job.set_query_status(query, "done")
        await _maybe_enrich(job)
        job.mark_completed()

    except asyncio.CancelledError:
        job.mark_cancelled()
        raise
    except Exception as e:  # noqa: BLE001 - surface any unexpected failure to the client
        logger.exception("job %s crashed", job.id)
        job.mark_failed(f"{type(e).__name__}: {e}")
    finally:
        if browser is not None:
            try:
                await browser.close()
            except Exception:  # pragma: no cover - best-effort cleanup
                pass
        if pw is not None:
            try:
                await pw.stop()
            except Exception:  # pragma: no cover
                pass


# ── Batch: a pool of workers draining a shared query queue ───────────────────
#
# One worker per proxy (whatever number you supply), each holding a single
# browser for its whole life and pacing itself between queries. This scales a
# small proxy pool across an arbitrarily large query list: 5 proxies and 1000
# queries run 5-wide, ~200 queries per IP, instead of demanding 1000 proxies.

_MAX_CONSECUTIVE_BLOCKS = 3  # retire a worker whose proxy is clearly burned
_QUERY_WATCHDOG_SEC = 30 * 60
_NETWORK_RECHECK_SEC = 15
_NETWORK_ERROR_MARKERS = (
    "err_internet_disconnected", "err_network_changed", "err_name_not_resolved",
    "err_connection_timed_out", "err_timed_out", "network is unreachable",
    "temporary failure in name resolution", "nodename nor servname",
)


def _looks_like_network_error(error: BaseException) -> bool:
    message = str(error).lower()
    return any(marker in message for marker in _NETWORK_ERROR_MARKERS)


def _connectivity_probe_sync() -> bool:
    """Check the host connection without using a customer proxy."""
    for url in ("https://www.google.com/generate_204", "https://1.1.1.1"):
        try:
            with urllib.request.urlopen(url, timeout=5) as response:
                if response.status < 500:
                    return True
        except Exception:
            continue
    return False


async def _internet_available() -> bool:
    return await asyncio.to_thread(_connectivity_probe_sync)


async def _wait_for_internet(job: Job, worker_id: int) -> None:
    """Wait indefinitely for verified host connectivity, with visible state."""
    job.emit({
        "type": "phase", "phase": "waiting_network",
        "message": f"[w{worker_id}] internet unavailable — job paused; checking every {_NETWORK_RECHECK_SEC}s",
        "worker": worker_id,
    })
    while not await _internet_available():
        await asyncio.sleep(_NETWORK_RECHECK_SEC)
    job.emit({
        "type": "log", "level": "success",
        "message": f"[w{worker_id}] internet restored — resuming queued work",
        "worker": worker_id,
    })
    job.emit({"type": "phase", "phase": "scraping", "worker": worker_id})


async def _batch_worker(
    job: Job,
    worker_id: int,
    queue: "asyncio.Queue[tuple[str, int]]",
    proxy: Proxy,
    config: ScraperConfig,
    failed: list[tuple[str, int]],
    retry_immediately: list[bool],
) -> None:
    """Drain queries off the shared queue using one browser on one proxy."""
    pw = browser = context = page = None

    def emit(ev: dict, query: str) -> None:
        job.emit({**ev, "query": query, "worker": worker_id})

    def wlog(level: str, message: str) -> None:
        getattr(logger, "warning" if level == "warn" else level, logger.info)("[w%d] %s", worker_id, message)
        job.emit({"type": "log", "level": level, "message": f"[w{worker_id}] {message}", "worker": worker_id})

    try:
        while True:
            if not await _internet_available():
                await _wait_for_internet(job, worker_id)
            wlog("info", f"launching browser on {proxy}")
            try:
                pw, browser, context = await launch(config, proxy=proxy)
                break
            except Exception as e:
                if _looks_like_network_error(e) and not await _internet_available():
                    wlog("warn", f"browser launch interrupted by internet outage: {type(e).__name__}: {e}")
                    await _wait_for_internet(job, worker_id)
                    continue
                raise
        page = await context.new_page()

        while True:
            try:
                ready = await _load_maps(page, config)
            except BlockDetected:
                ready = False
            if ready:
                break
            if not await _internet_available():
                wlog("warn", "internet dropped while loading Maps")
                await _wait_for_internet(job, worker_id)
                continue
            wlog("error", "could not load maps while host internet is healthy — proxy likely failed; retiring worker")
            return

        first = True
        consecutive_blocks = 0

        while True:
            try:
                query, attempt = queue.get_nowait()
            except asyncio.QueueEmpty:
                break

            try:
                # Throttle between queries on the same IP — the main anti-ban lever.
                if not first:
                    pause = human_delay(config.query_delay_min, config.query_delay_max) / 1000
                    await asyncio.sleep(pause)
                first = False

                job.set_query_status(query, "running", attempt=attempt)
                try:
                    results = await asyncio.wait_for(
                        scrape_query(page, query, config, on_event=lambda ev, q=query: emit(ev, q)),
                        timeout=_QUERY_WATCHDOG_SEC,
                    )
                    if not results:
                        wlog("warn", f'"{query}" returned zero — retrying once in the warmed browser')
                        try:
                            await clear_search(page)
                        except Exception:
                            await page.goto(build_maps_url(config.center, config.zoom), timeout=config.timeout_ms)
                            await page.wait_for_load_state("domcontentloaded")
                        await page.wait_for_timeout(config.page_load_wait)
                        results = await asyncio.wait_for(
                            scrape_query(page, query, config, on_event=lambda ev, q=query: emit(ev, q)),
                            timeout=_QUERY_WATCHDOG_SEC,
                        )
                    if not results:
                        failed.append((query, attempt))
                        reason = "Google explicitly returned an empty result after two searches"
                        job.set_query_status(query, "queued", attempt=attempt, last_error=reason)
                        wlog("warn", f'"{query}" was still empty — queued for another proxy/pass')
                    else:
                        job.set_query_status(query, "done")
                        consecutive_blocks = 0
                except BlockDetected as e:
                    failed.append((query, attempt))
                    reason = f"proxy blocked/captcha: {e}"
                    job.set_query_status(query, "blocked", attempt=attempt, last_error=reason)
                    consecutive_blocks += 1
                    wlog("warn", f'"{query}" {reason} — queued for retry')
                    if consecutive_blocks >= _MAX_CONSECUTIVE_BLOCKS:
                        wlog("error", "proxy looks burned — retiring worker")
                        break
                except Exception as e:  # selector/navigation failures are retryable
                    may_be_outage = _looks_like_network_error(e) or isinstance(e, ListingExtractionError)
                    global_outage = may_be_outage and not await _internet_available()
                    failed.append((query, attempt - 1 if global_outage else attempt))
                    if global_outage:
                        retry_immediately.append(True)
                    if isinstance(e, QueryLoadError):
                        category = "result UI failed"
                    elif isinstance(e, asyncio.TimeoutError):
                        category = f"query watchdog exceeded {_QUERY_WATCHDOG_SEC}s"
                    else:
                        category = "network/interaction failed"
                    reason = f"{category}: {type(e).__name__}: {e}"
                    job.set_query_status(query, "queued", attempt=attempt, last_error=reason)
                    wlog("warn", f'"{query}" {reason} — queued for retry')
                    if global_outage:
                        await _wait_for_internet(job, worker_id)

                # Reset the search box ready for the next query.
                try:
                    await clear_search(page)
                except Exception:
                    try:
                        await page.goto(build_maps_url(config.center, config.zoom), timeout=config.timeout_ms)
                        await page.wait_for_load_state("domcontentloaded")
                    except Exception as e:
                        if _looks_like_network_error(e) and not await _internet_available():
                            wlog("warn", f"internet dropped during browser recovery: {type(e).__name__}: {e}")
                            await _wait_for_internet(job, worker_id)
                            retry_immediately.append(True)
                            try:
                                await page.goto(
                                    build_maps_url(config.center, config.zoom),
                                    timeout=config.timeout_ms,
                                    wait_until="domcontentloaded",
                                )
                                continue
                            except Exception as retry_error:
                                e = retry_error
                        wlog(
                            "error",
                            f"proxy/browser recovery failed ({type(e).__name__}: {e}) — retiring worker; queued work will move to another proxy",
                        )
                        break
            finally:
                queue.task_done()

    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001 - one worker must not sink the batch
        logger.exception("batch worker %d crashed", worker_id)
        wlog("error", f"crashed: {type(e).__name__}: {e}")
    finally:
        if browser is not None:
            try:
                await browser.close()
            except Exception:  # pragma: no cover - best-effort cleanup
                pass
        if pw is not None:
            try:
                await pw.stop()
            except Exception:  # pragma: no cover
                pass


def resolve_workers(n_proxies: int, n_queries: int) -> int:
    """One worker per proxy, never more than there are queries."""
    return max(1, min(n_proxies, n_queries))


async def run_batch_job(job: Job) -> None:
    """Run a query list across a pool of proxies, retrying blocked queries."""
    params = job.params
    raw_proxies: list[str] = list(params.get("proxies") or [])
    config = _build_config(params)

    # Only queries that have not already completed. On a fresh job that is all of
    # them; on a resumed job it is exactly what is left — which is what makes
    # "continue where it stopped" work.
    queries: list[str] = [
        q for q in job.query_list if job.queries.get(q, {}).get("status") != "done"
    ]

    try:
        job.mark_running()

        if not queries:
            job.emit({"type": "log", "level": "info", "message": "nothing left to do — all queries already completed"})
            job.mark_completed()
            return

        try:
            proxies = [parse_proxy_string(p) for p in raw_proxies]
        except ValueError as e:
            job.mark_failed(f"invalid proxy: {e}")
            return
        if not proxies:
            job.mark_failed("batch mode needs at least one proxy")
            return

        n_workers = resolve_workers(len(proxies), len(queries))
        job.emit({
            "type": "log", "level": "info",
            "message": (
                f"{len(queries)} queries · {len(proxies)} proxies · {n_workers} parallel workers"
                f" · {config.query_delay_min // 1000}-{config.query_delay_max // 1000}s between queries"
            ),
        })

        pending: list[tuple[str, int]] = [(q, 1) for q in queries]
        pass_no = 1

        while pending:
            if pass_no > 1:
                job.emit({"type": "log", "level": "info",
                          "message": f"retry pass {pass_no} — {len(pending)} queries"})

            queue: asyncio.Queue[tuple[str, int]] = asyncio.Queue()
            for item in pending:
                queue.put_nowait(item)

            failed: list[tuple[str, int]] = []
            retry_immediately: list[bool] = []
            n = resolve_workers(len(proxies), len(pending))
            tasks = [
                asyncio.create_task(_batch_worker(
                    job, i + 1, queue, proxies[i], config, failed, retry_immediately
                ))
                for i in range(n)
            ]
            await asyncio.gather(*tasks)

            # Anything still queued (every worker retired) is retried too.
            while not queue.empty():
                try:
                    failed.append(queue.get_nowait())
                except asyncio.QueueEmpty:
                    break

            pending = [(q, a + 1) for q, a in failed if a < config.max_query_attempts]
            for q, a in failed:
                if a >= config.max_query_attempts:
                    job.set_query_status(q, "failed")

            pass_no += 1
            if pending:
                job.emit({
                    "type": "log", "level": "info",
                    "message": (
                        f"{'internet restored; retrying' if retry_immediately else f'cooling down {config.retry_pass_cooldown_sec:.0f}s before retrying'} "
                        f"{len(pending)} incomplete queries (see each query's last error)"
                    ),
                })
                if not retry_immediately:
                    await asyncio.sleep(config.retry_pass_cooldown_sec)

        states = [job.queries[q]["status"] for q in queries if q in job.queries]
        if states and all(s == "failed" for s in states):
            job.mark_failed("every query failed — check your proxies or try again shortly")
        else:
            failed_queries = [q for q in queries if job.queries.get(q, {}).get("status") == "failed"]
            if failed_queries:
                job.emit({
                    "type": "log", "level": "warn",
                    "message": f"completed with {len(failed_queries)} failed queries; inspect their last_error before exporting",
                })
            await _maybe_enrich(job)
            job.mark_completed()

    except asyncio.CancelledError:
        job.mark_cancelled()
        raise
    except Exception as e:  # noqa: BLE001
        logger.exception("batch job %s crashed", job.id)
        job.mark_failed(f"{type(e).__name__}: {e}")


# ── Email enrichment ─────────────────────────────────────────────────────────
#
# A decoupled pass that runs *after* the scrape: the browser part is done, the
# results are durably saved, and now we fetch each business website concurrently
# to find a contact email. It is deliberately non-fatal — a website that is down,
# hostile, or publishes no email is a normal outcome, never a reason to fail the
# job or lose scraped data.

async def enrich_job(
    job: Job,
    *,
    force: bool = False,
    fetcher: Optional[Fetcher] = None,
) -> dict:
    """Find and persist a contact email for each of a job's business websites.

    Writes the best address onto ``email`` (and the full set + source URL onto
    ``emails_all`` / ``email_source_url``), streaming ``email`` progress events.
    Returns a small summary dict. ``fetcher`` is injectable for testing; in
    production it defaults to the fast HTTP fetcher, with an optional stealth
    browser escalation when ``email_render_fallback`` is set on the job params.
    """
    rows = db.websites_to_enrich(job.id, include_have_email=force)
    if not rows:
        job.emit({"type": "log", "level": "info",
                  "message": "email enrichment: no websites left to process"})
        return {"targeted": 0, "found": 0, "domains": 0}

    job.emit({"type": "phase", "phase": "enriching",
              "message": f"finding emails across {len(rows)} website(s)"})

    # Buffer DB writes and flush in batches to stay off the per-row commit path.
    pending: list[tuple[int, str, str, str]] = []

    def flush() -> None:
        if pending:
            try:
                db.set_result_emails(job.id, pending)
            except Exception:  # pragma: no cover - never lose the pass to one write
                logger.exception("failed to persist enriched emails for job %s", job.id)
            pending.clear()

    def on_result(row: dict, res: SiteEmailResult) -> None:
        if res.status == "found" and res.best_email:
            pending.append((row["id"], res.best_email, ",".join(res.emails), res.source_url))
            job.emit({"type": "email", "status": "found", "email": res.best_email,
                      "website": row.get("website"), "business_id": row["id"]})
            if len(pending) >= 50:
                flush()
        elif res.status in ("none", "blocked", "error"):
            job.emit({"type": "email", "status": res.status,
                      "website": row.get("website"), "business_id": row["id"]})

    # Optional stealth-browser escalation for antibot-protected sites.
    fallback: Optional[Fetcher] = None
    pw = browser = context = None
    if fetcher is None and job.params.get("email_render_fallback"):
        try:
            config = _build_config(job.params)
            pw, browser, context = await launch(config, proxy=None)
            fallback = BrowserFetcher(context)
            job.emit({"type": "log", "level": "info",
                      "message": "email enrichment: stealth-browser fallback enabled for blocked sites"})
        except Exception:  # pragma: no cover - fall back to HTTP-only
            logger.exception("could not launch render-fallback browser; continuing HTTP-only")

    active = fetcher or HttpFetcher()
    try:
        summary = await enrich_rows(
            rows,
            fetcher=active,
            fallback=fallback,
            concurrency=int(job.params.get("email_concurrency", DEFAULT_CONCURRENCY)),
            max_pages=int(job.params.get("email_max_pages", DEFAULT_MAX_PAGES)),
            force=force,
            on_result=on_result,
        )
    finally:
        flush()
        if browser is not None:
            try:
                await browser.close()
            except Exception:  # pragma: no cover
                pass
        if pw is not None:
            try:
                await pw.stop()
            except Exception:  # pragma: no cover
                pass

    # Reconcile the live counter with SQL truth before the summary broadcast so
    # the "with email" stat is exact.
    job.refresh_email_count()
    job.emit({
        "type": "log", "level": "success",
        "message": (
            f"email enrichment done — {summary.found}/{summary.targeted} businesses got an email "
            f"across {summary.domains} site(s)"
            + (f", {summary.blocked} blocked" if summary.blocked else "")
            + (f", {summary.errors} unreachable" if summary.errors else "")
        ),
    })
    return {
        "targeted": summary.targeted, "found": summary.found,
        "domains": summary.domains, "blocked": summary.blocked, "errors": summary.errors,
    }


async def _maybe_enrich(job: Job) -> None:
    """Run the opt-in enrichment phase after a scrape, swallowing failures.

    Enrichment must never turn a good scrape into a failed job, so any error is
    logged and surfaced but does not propagate. Cancellation still propagates so
    a user cancel during enrichment tears the task down.
    """
    if not job.params.get("enrich_emails"):
        return
    try:
        await enrich_job(job)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001
        logger.exception("email enrichment failed for job %s", job.id)
        job.emit({"type": "log", "level": "warn",
                  "message": "email enrichment failed — scraped results are unaffected"})


async def run_manual_enrichment(job: Job, force: bool = False) -> None:
    """Drive a standalone enrichment pass on an already-finished job.

    The job's status is flipped to running by ``begin_enrichment`` (in the
    endpoint, before this task starts) and restored to completed here.
    """
    try:
        await enrich_job(job, force=force)
    except asyncio.CancelledError:
        job.mark_cancelled()
        raise
    except Exception:  # noqa: BLE001 - enrichment is best-effort
        logger.exception("manual enrichment failed for job %s", job.id)
        job.emit({"type": "log", "level": "warn", "message": "email enrichment hit an error — partial results kept"})
    job.end_enrichment()


# ── Exports ──────────────────────────────────────────────────────────────────

def results_to_bytes(results: list[dict], fmt: str) -> tuple[bytes, str, str]:
    """Serialise scrape results into downloadable bytes.

    Returns ``(payload, media_type, file_extension)``. When results carry a
    ``query`` tag (batch mode) it becomes the leading column.
    """
    import pandas as pd

    has_query = any("query" in r for r in results)
    columns = (["query"] + _COLUMNS) if has_query else _COLUMNS
    df = pd.DataFrame(results).reindex(columns=columns) if results else pd.DataFrame(columns=columns)

    if fmt == "csv":
        return df.to_csv(index=False).encode("utf-8"), "text/csv", "csv"

    if fmt == "json":
        return (
            df.to_json(orient="records", indent=2).encode("utf-8"),
            "application/json",
            "json",
        )

    if fmt == "xlsx":
        buf = io.BytesIO()
        with pd.ExcelWriter(buf, engine="openpyxl") as writer:
            df.to_excel(writer, index=False, sheet_name="businesses")
        return (
            buf.getvalue(),
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "xlsx",
        )

    raise ValueError(f"unsupported export format '{fmt}'")


def save_results(results: list[dict], basename: str, fmt: str = "all") -> list[Path]:
    """Write results to the project's data/ folder and return the paths written.

    ``fmt`` may be ``all`` (csv + xlsx + json) or a single format. The folder is
    created on demand.
    """
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    formats = ["csv", "xlsx", "json"] if fmt == "all" else [fmt]
    paths: list[Path] = []
    for f in formats:
        payload, _media, ext = results_to_bytes(results, f)
        path = DATA_DIR / f"{basename}.{ext}"
        path.write_bytes(payload)
        paths.append(path)
    return paths
