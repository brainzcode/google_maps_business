"""Async orchestration for finding a contact email behind each business website.

Separation of concerns:

  * :mod:`google_maps.email_extract` decides *what* an email is (pure, exhaustively
    tested — the accuracy guarantee lives there).
  * This module decides *how we get the HTML* and *how we run it at scale*:
    normalising the website URL, fetching a small budget of pages per site,
    deduplicating work per registrable domain, bounding concurrency, and — above
    all — isolating every per-site failure so one dead or hostile site can never
    sink the pass.

Fetching is pluggable via the :class:`Fetcher` protocol. The default
:class:`HttpFetcher` is a fast, dependency-free async wrapper over ``urllib``
with browser-like headers and a broken-TLS fallback. :class:`BrowserFetcher`
escalates blocked sites through the project's existing stealth browser — this is
the honest ceiling on "bypass antibot": it defeats JS/redirect challenges, but no
fetcher can clear a hard interactive CAPTCHA, and that is a *skip*, not a bug.
"""

from __future__ import annotations

import asyncio
import gzip
import logging
import re
import ssl
import urllib.error
import urllib.request
import zlib
from dataclasses import dataclass, field
from typing import Any, Callable, Optional, Protocol

from google_maps.email_extract import (
    extract_emails,
    find_contact_links,
    rank_emails,
    site_host,
)

logger = logging.getLogger(__name__)

# Tuning. Email fetching hits unrelated third-party hosts with none of Google's
# anti-ban constraints, so we go wide — this, not the database, is the speed
# lever. Budgets are deliberately small so one slow site cannot stall the pass.
DEFAULT_CONCURRENCY = 25
DEFAULT_MAX_PAGES = 3          # homepage + up to 2 contact/about pages
DEFAULT_TIMEOUT = 8.0          # seconds per HTTP request
MAX_BYTES = 1_500_000         # cap page size; email lives near the top anyway

_DEFAULT_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
)

# Body markers that mean an antibot wall answered instead of the site.
_CHALLENGE_MARKERS = (
    "just a moment", "cf-browser-verification", "attention required",
    "checking your browser", "cf-challenge", "_cf_chl_opt", "px-captcha",
    "captcha-delivery", "please enable javascript and cookies",
)
_BLOCK_STATUSES = frozenset({401, 403, 406, 429, 503})


# ── Results ──────────────────────────────────────────────────────────────────

@dataclass
class FetchResult:
    """Outcome of a single page fetch."""

    url: str
    status: int = 0
    html: str = ""
    error: str = ""
    blocked: bool = False

    @property
    def ok(self) -> bool:
        return bool(self.html) and not self.error


@dataclass
class SiteEmailResult:
    """Per-website enrichment outcome, shared across every row on that domain."""

    website: str
    best_email: str = ""
    emails: list[str] = field(default_factory=list)
    source_url: str = ""
    status: str = "none"          # found | none | error | blocked | skipped
    detail: str = ""
    pages_fetched: int = 0


# ── Fetcher protocol + implementations ───────────────────────────────────────

class Fetcher(Protocol):
    async def fetch(self, url: str) -> FetchResult: ...


class HttpFetcher:
    """Fast async HTTP GET over ``urllib`` run in a worker thread.

    Sends browser-like headers, follows redirects, decompresses gzip/deflate,
    caps the read size, and retries once without TLS verification for the many
    small-business sites with broken certificate chains.
    """

    def __init__(
        self,
        timeout: float = DEFAULT_TIMEOUT,
        max_bytes: int = MAX_BYTES,
        user_agent: str = _DEFAULT_UA,
    ) -> None:
        self.timeout = timeout
        self.max_bytes = max_bytes
        self.user_agent = user_agent

    def _headers(self) -> dict[str, str]:
        return {
            "User-Agent": self.user_agent,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Accept-Encoding": "gzip, deflate",
            "Upgrade-Insecure-Requests": "1",
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "none",
            "Connection": "close",
        }

    def _fetch_sync(self, url: str) -> FetchResult:
        req = urllib.request.Request(url, headers=self._headers())

        def _open(ctx: Optional[ssl.SSLContext]):
            return urllib.request.urlopen(req, timeout=self.timeout, context=ctx)

        try:
            try:
                resp = _open(ssl.create_default_context())
            except urllib.error.URLError as e:
                # Broken/self-signed cert (very common on small-biz sites) →
                # retry once with verification disabled.
                if isinstance(getattr(e, "reason", None), ssl.SSLError) or "certificate" in str(e).lower():
                    resp = _open(ssl._create_unverified_context())
                else:
                    raise
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = self._decode(e.read(self.max_bytes), e.headers.get("Content-Encoding", ""))
            except Exception:  # pragma: no cover - body is best-effort on an error page
                pass
            blocked = e.code in _BLOCK_STATUSES or _looks_challenged(body)
            return FetchResult(url, e.code, body if not blocked else "", f"HTTP {e.code}", blocked)
        except Exception as e:  # noqa: BLE001 - DNS, timeout, refused, reset …
            return FetchResult(url, 0, "", f"{type(e).__name__}: {e}")

        try:
            with resp:
                ctype = (resp.headers.get("Content-Type") or "").lower()
                if ctype and "html" not in ctype and "xml" not in ctype and "text" not in ctype:
                    return FetchResult(resp.url, getattr(resp, "status", 200), "", f"non-HTML ({ctype})")
                raw = resp.read(self.max_bytes)
                html = self._decode(raw, resp.headers.get("Content-Encoding", ""))
                status = getattr(resp, "status", 200)
                if _looks_challenged(html):
                    return FetchResult(resp.url, status, "", "antibot challenge", blocked=True)
                return FetchResult(resp.url, status, html)
        except Exception as e:  # noqa: BLE001
            return FetchResult(url, 0, "", f"{type(e).__name__}: {e}")

    @staticmethod
    def _decode(raw: bytes, encoding: str) -> str:
        encoding = (encoding or "").lower()
        try:
            if "gzip" in encoding:
                raw = gzip.decompress(raw)
            elif "deflate" in encoding:
                raw = zlib.decompress(raw, -zlib.MAX_WBITS) if raw[:1] != b"x" else zlib.decompress(raw)
        except Exception:  # pragma: no cover - fall back to raw bytes on bad stream
            pass
        return raw.decode("utf-8", errors="replace")

    async def fetch(self, url: str) -> FetchResult:
        return await asyncio.to_thread(self._fetch_sync, url)


class BrowserFetcher:
    """Escalation fetcher: renders a URL through a Playwright stealth context.

    Reuses the project's existing anti-detection browser to clear JS/redirect
    challenges that a plain HTTP GET cannot. Kept intentionally thin; one page is
    opened and closed per fetch on the shared context.
    """

    def __init__(self, context: Any, timeout_ms: int = 15_000) -> None:
        self.context = context
        self.timeout_ms = timeout_ms

    async def fetch(self, url: str) -> FetchResult:
        page = await self.context.new_page()
        try:
            resp = await page.goto(url, timeout=self.timeout_ms, wait_until="domcontentloaded")
            html = await page.content()
            status = resp.status if resp is not None else 0
            if _looks_challenged(html):
                return FetchResult(url, status, "", "antibot challenge", blocked=True)
            return FetchResult(url, status, html)
        except Exception as e:  # noqa: BLE001
            return FetchResult(url, 0, "", f"{type(e).__name__}: {e}")
        finally:
            try:
                await page.close()
            except Exception:  # pragma: no cover - best-effort
                pass


def _looks_challenged(html: str) -> bool:
    if not html:
        return False
    low = html[:4000].lower()
    return any(marker in low for marker in _CHALLENGE_MARKERS)


# ── URL normalisation ────────────────────────────────────────────────────────

def normalize_website(url: str) -> str:
    """Return a fetchable absolute URL, or ``""`` if the input is unusable."""
    if not url:
        return ""
    url = url.strip()
    if not url or " " in url:
        # A bare display value with spaces isn't a URL we can fetch.
        url = url.split()[0] if url.split() else ""
        if not url:
            return ""
    if not re.match(r"^https?://", url, re.IGNORECASE):
        url = "https://" + url.lstrip("/")
    if not site_host(url):
        return ""
    return url


def _scheme_variants(url: str) -> list[str]:
    """The URL plus an http:// fallback, so an https-only failure still tries."""
    variants = [url]
    if url.startswith("https://"):
        variants.append("http://" + url[len("https://"):])
    return variants


# ── Single-site enrichment ───────────────────────────────────────────────────

async def enrich_one(
    website: str,
    fetcher: Fetcher,
    *,
    max_pages: int = DEFAULT_MAX_PAGES,
    fallback: Optional[Fetcher] = None,
) -> SiteEmailResult:
    """Find the best contact email behind one website.

    Fetches the homepage, then — only if needed — a small budget of same-site
    contact/about pages, stopping at the first page that yields an address. If
    the primary fetcher reports an antibot block and a ``fallback`` fetcher is
    supplied, the page is retried through it.
    """
    normalized = normalize_website(website)
    result = SiteEmailResult(website=website)
    if not normalized:
        result.status = "error"
        result.detail = "unusable website URL"
        return result

    async def _get(url: str) -> FetchResult:
        last = FetchResult(url, error="not attempted")
        for variant in _scheme_variants(url):
            last = await fetcher.fetch(variant)
            if last.blocked and fallback is not None:
                fb = await fallback.fetch(variant)
                if fb.ok:
                    return fb
                last = fb
            if last.ok:
                return last
        return last

    all_emails: list[str] = []
    home = await _get(normalized)
    result.pages_fetched += 1

    if home.blocked:
        result.status = "blocked"
        result.detail = "antibot challenge could not be cleared"
        return result
    if not home.ok:
        result.status = "error"
        result.detail = home.error
        return result

    base_url = home.url or normalized
    home_emails = extract_emails(home.html, base_url)
    if home_emails:
        all_emails.extend(home_emails)
        result.source_url = base_url
    else:
        # No email on the homepage — spend the remaining page budget on the most
        # promising same-site contact/about links.
        for link in find_contact_links(home.html, base_url, cap=max_pages - 1):
            if result.pages_fetched >= max_pages:
                break
            page = await _get(link)
            result.pages_fetched += 1
            if not page.ok:
                continue
            found = extract_emails(page.html, page.url or link)
            if found:
                all_emails.extend(found)
                if not result.source_url:
                    result.source_url = page.url or link
                break

    ranked = rank_emails(all_emails, base_url)
    if ranked:
        result.emails = ranked
        result.best_email = ranked[0]
        result.status = "found"
    else:
        result.status = "none"
    return result


# ── Batch orchestration ──────────────────────────────────────────────────────

@dataclass
class EnrichSummary:
    total_rows: int = 0
    targeted: int = 0
    skipped: int = 0
    domains: int = 0
    found: int = 0
    none: int = 0
    errors: int = 0
    blocked: int = 0


# A callback invoked once per processed row: (row, result) -> None.
ResultCallback = Callable[[dict, SiteEmailResult], None]


async def enrich_rows(
    rows: list[dict],
    *,
    fetcher: Optional[Fetcher] = None,
    fallback: Optional[Fetcher] = None,
    concurrency: int = DEFAULT_CONCURRENCY,
    max_pages: int = DEFAULT_MAX_PAGES,
    force: bool = False,
    on_result: Optional[ResultCallback] = None,
    should_stop: Optional[Callable[[], bool]] = None,
) -> EnrichSummary:
    """Enrich many business rows concurrently, fetching each domain only once.

    ``rows`` are dicts carrying at least ``website``; ``email`` (if already set)
    causes a skip unless ``force``. Every distinct registrable host is fetched
    once and its result applied to all rows sharing it. ``on_result`` fires once
    per processed row for persistence/progress. Per-domain failures are isolated;
    only :class:`asyncio.CancelledError` propagates.
    """
    fetcher = fetcher or HttpFetcher()
    summary = EnrichSummary(total_rows=len(rows))

    # Partition into work vs skips, and group work by host so shared domains are
    # fetched once. Preserve first-seen order for deterministic behaviour.
    host_rows: dict[str, list[dict]] = {}
    host_seed: dict[str, str] = {}
    for row in rows:
        website = (row.get("website") or "").strip()
        has_email = bool((row.get("email") or "").strip())
        if not website or (has_email and not force):
            summary.skipped += 1
            if on_result is not None:
                on_result(row, SiteEmailResult(website=website, status="skipped"))
            continue
        host = site_host(website) or website.lower()
        host_rows.setdefault(host, []).append(row)
        host_seed.setdefault(host, website)
        summary.targeted += 1

    summary.domains = len(host_rows)
    if not host_rows:
        return summary

    sem = asyncio.Semaphore(max(1, concurrency))

    async def _run_host(host: str) -> tuple[str, SiteEmailResult]:
        async with sem:
            if should_stop is not None and should_stop():
                return host, SiteEmailResult(website=host_seed[host], status="skipped", detail="stopped")
            try:
                res = await enrich_one(
                    host_seed[host], fetcher, max_pages=max_pages, fallback=fallback
                )
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - one bad site never sinks the pass
                logger.warning("enrichment failed for %s: %s", host, e)
                res = SiteEmailResult(website=host_seed[host], status="error", detail=str(e))
            return host, res

    tasks = [asyncio.create_task(_run_host(h)) for h in host_rows]
    try:
        for coro in asyncio.as_completed(tasks):
            host, res = await coro
            rows_for_host = host_rows[host]
            # Counters are per-business: a domain shared by three rows that yields
            # an email means three businesses were enriched. This keeps
            # found + none + errors + blocked == targeted.
            n = len(rows_for_host)
            if res.status == "found":
                summary.found += n
            elif res.status == "blocked":
                summary.blocked += n
            elif res.status == "error":
                summary.errors += n
            else:
                summary.none += n
            # Apply the domain's single result to every row that shares it.
            for row in rows_for_host:
                if on_result is not None:
                    on_result(row, res)
    except BaseException:
        # Cancellation or any unexpected error: stop the rest of the pass cleanly.
        for t in tasks:
            t.cancel()
        raise

    return summary
