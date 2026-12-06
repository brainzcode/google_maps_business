"""Core async scraping engine for Google Maps business listings."""

from __future__ import annotations

import asyncio
import logging
import sys
from typing import Any, Callable, Optional
from urllib.parse import quote

from playwright.async_api import Page
from playwright.async_api import TimeoutError as PwTimeout

from google_maps.config import ScraperConfig
from google_maps.models import Business, BusinessList
from google_maps.retry import retry, RetryExhausted
from google_maps.utils import (
    coords_from_url,
    human_delay,
    parse_rating,
    parse_review_count,
    parse_price_level,
)

logger = logging.getLogger(__name__)

# ── Progress reporting ──────────────────────────────────────────────────────
# An optional callback that receives structured progress events. Passing one is
# purely additive: when ``on_event`` is ``None`` (the default and the CLI's
# behaviour) nothing changes. The FastAPI layer uses it to stream live updates.
EventCallback = Optional[Callable[[dict], None]]


def _emit(on_event: EventCallback, **payload: Any) -> None:
    """Fire a progress event, swallowing any callback error.

    Progress reporting must never break a scrape, so a misbehaving callback is
    logged at debug level and otherwise ignored.
    """
    if on_event is None:
        return
    try:
        on_event(payload)
    except Exception:  # pragma: no cover - defensive
        logger.debug("progress callback raised", exc_info=True)


# ── Selectors (with fallbacks) ──────────────────────────────────────────────

LISTING = 'a[href*="/maps/place/"].hfpxzc'
FEED = 'div[role="feed"]'
# Feed-scoped place links. The bare LISTING selector also matches the place
# links Google injects into the detail panel once a listing is opened, which
# would inflate/reorder a positional (nth-based) collection and cause the same
# business to be clicked repeatedly. Scoping to the feed keeps the set stable.
FEED_LISTING = f'{FEED} {LISTING}'
# Maps can briefly retain a hidden, stale omnibox during a rerender. Restricting
# the locator to the visible combobox prevents Playwright strict/actionability
# errors when more than one input[name=q] exists in the DOM.
SEARCHBOX = 'input[name="q"][role="combobox"]:visible'
END_TEXT = "You've reached the end of the list"

# Per-listing navigation budget. Kept well under the page-level timeout so a
# dead/slow listing fails fast instead of burning the full retry allowance.
LISTING_NAV_TIMEOUT_MS = 20_000
# Hard ceiling around all retries for one listing. Without this, several slow
# navigations plus backoff can make extraction look frozen for minutes.
LISTING_EXTRACTION_TIMEOUT_SEC = 60

# Each field has a primary selector and optional fallbacks
FIELD_SELECTORS: dict[str, list[str]] = {
    "address": [
        'button[data-item-id="address"] div.fontBodyMedium',
        '[data-item-id="address"]',
    ],
    "website_text": [
        'a[data-item-id="authority"] div.fontBodyMedium',
        '[data-item-id="authority"]',
    ],
    "phone_text": [
        'button[data-item-id^="phone:tel:"] div.fontBodyMedium',
        '[data-item-id^="phone:tel:"]',
    ],
    "plus_code": [
        'button[data-item-id="oloc"] div.fontBodyMedium',
        '[data-item-id="oloc"]',
    ],
}

NAME_SELECTORS = ["h1", "h2.fontHeadlineLarge"]
# Headings to skip — exact matches and prefixes
_IGNORED_NAMES_EXACT = {"Results", "Google Maps"}
_IGNORED_NAMES_PREFIX = ("Sponsored",)
CATEGORY_SELECTORS = [
    'button[jsaction*="pane.rating.category"]',
    'button[jsaction*="category"]',
]
RATING_SELECTORS = [
    'div[jsaction*="pane.reviewChart.moreReviews"] div[role="img"]',
    'div[role="img"][aria-label*="star"]',
    'span[role="img"][aria-label*="star"]',
]
REVIEW_SELECTORS = [
    'button[jsaction*="pane.reviewChart.moreReviews"]',
    'span[aria-label*="review"]',
]
HOURS_SELECTORS = ['[data-item-id="oh"]']
SERVICE_SELECTORS = ['div[aria-label*="Service options"]']

# Phrases Google shows when it thinks the client is a bot or the IP is
# rate-limited. Case-insensitive substring match against the page HTML.
_BLOCK_MARKERS = (
    "unusual traffic from your computer",
    "our systems have detected unusual traffic",
    "to continue, please type the characters",
    "/sorry/index",
    "recaptcha",
)


class BlockDetected(Exception):
    """Raised when Google serves a captcha or 'unusual traffic' page."""


class QueryLoadError(Exception):
    """Raised when Maps never renders a result or an explicit empty state."""


class ListingExtractionError(Exception):
    """Raised when a listing cannot be safely completed within its watchdog."""


def _is_network_navigation_error(error: BaseException) -> bool:
    message = str(error).lower()
    return any(marker in message for marker in (
        "err_internet_disconnected", "err_network_changed", "err_name_not_resolved",
        "err_connection_timed_out", "err_timed_out", "network is unreachable",
        "temporary failure in name resolution", "nodename nor servname",
    ))


def search_box(page: Page):
    """Return the currently visible Maps omnibox as a single locator."""
    return page.locator(SEARCHBOX).first


async def clear_search(page: Page) -> None:
    """Clear the actionable Maps omnibox."""
    box = search_box(page)
    await box.wait_for(state="visible", timeout=10_000)
    await box.fill("")


async def submit_search(page: Page, query: str) -> None:
    """Fill and submit a query through the exact actionable omnibox."""
    box = search_box(page)
    await box.wait_for(state="visible", timeout=15_000)
    await box.fill(query)
    await page.wait_for_timeout(human_delay(200, 500))
    await box.press("Enter")


# ── Low-level page helpers ──────────────────────────────────────────────────

async def _text(page: Page, selectors: list[str], timeout: int = 2000) -> str:
    """Return inner text from the first matching selector, or empty string."""
    for sel in selectors:
        try:
            loc = page.locator(sel)
            if await loc.count() > 0:
                text = await loc.first.inner_text(timeout=timeout)
                if text and text.strip():
                    return text.strip()
        except Exception:
            continue
    return ""


async def _attr(page: Page, selectors: list[str], attr: str, timeout: int = 2000) -> str:
    """Return attribute value from the first matching selector, or empty string."""
    for sel in selectors:
        try:
            loc = page.locator(sel)
            if await loc.count() > 0:
                val = await loc.first.get_attribute(attr, timeout=timeout)
                if val and val.strip():
                    return val.strip()
        except Exception:
            continue
    return ""


async def detect_block(page: Page) -> bool:
    """Return True if the current page looks like a Google block / captcha."""
    try:
        url = (page.url or "").lower()
        for marker in _BLOCK_MARKERS:
            if marker in url:
                return True
        # Fast substring check on HTML
        html = (await page.content()).lower()
    except Exception:
        return False
    return any(marker in html for marker in _BLOCK_MARKERS)


# ── Extraction ──────────────────────────────────────────────────────────────

async def extract_business(page: Page, config: ScraperConfig) -> Business:
    """Pull every available field from the open business detail panel."""
    b = Business()

    # Name — skip generic headings like "Results" and "Sponsored ..."
    for sel in NAME_SELECTORS:
        try:
            els = await page.locator(sel).all()
            for el in els:
                raw = (await el.inner_text(timeout=2000)).strip()
                # Take only the first line (Google sometimes appends icons/child text)
                text = raw.split("\n")[0].strip()
                if not text:
                    continue
                if text in _IGNORED_NAMES_EXACT:
                    continue
                if text.startswith(_IGNORED_NAMES_PREFIX):
                    continue
                b.name = text
                break
        except Exception:
            continue
        if b.name:
            break

    # Category
    b.category = await _text(page, CATEGORY_SELECTORS)

    # Rating
    label = await _attr(page, RATING_SELECTORS, "aria-label")
    if label:
        b.rating = parse_rating(label)

    # Review count
    for sel in REVIEW_SELECTORS:
        raw = await _text(page, [sel]) or await _attr(page, [sel], "aria-label")
        if raw:
            b.reviews = parse_review_count(raw)
            if b.reviews is not None:
                break

    # Price level
    price_label = await _attr(page, ['span[aria-label*="Price"]'], "aria-label")
    if price_label:
        b.price_level = parse_price_level(price_label)

    # Address
    b.address = await _text(page, FIELD_SELECTORS["address"])

    # Plus code
    b.plus_code = await _text(page, FIELD_SELECTORS["plus_code"])

    # Website — prefer the actual href over truncated display text
    href = await _attr(page, ['a[data-item-id="authority"]'], "href")
    if href and not href.startswith("https://www.google"):
        b.website = href
    else:
        b.website = await _text(page, FIELD_SELECTORS["website_text"])

    # Phone — prefer clean number from data attribute
    phone_attr = await _attr(page, ['button[data-item-id^="phone:tel:"]'], "data-item-id")
    if phone_attr:
        b.phone = phone_attr.replace("phone:tel:", "")
    else:
        b.phone = await _text(page, FIELD_SELECTORS["phone_text"])

    # Email — check data-item-id and mailto links
    email_attr = await _attr(page, ['[data-item-id^="email"]'], "data-item-id")
    if email_attr:
        b.email = email_attr.replace("email:", "").replace("mailto:", "")
    else:
        mailto_href = await _attr(page, ['a[href^="mailto:"]'], "href")
        if mailto_href:
            b.email = mailto_href.replace("mailto:", "").split("?")[0]

    # Hours
    h = await _attr(page, HOURS_SELECTORS, "aria-label")
    b.hours = h if h else await _text(page, HOURS_SELECTORS)

    # Status
    for status_text in ["Temporarily closed", "Permanently closed"]:
        try:
            loc = page.locator(f'span:has-text("{status_text}")')
            if await loc.count() > 0:
                b.status = status_text
                break
        except Exception:
            continue
    else:
        hours_span = await _text(page, ['[data-item-id="oh"] span'])
        if "Closed" in hours_span or "Open" in hours_span:
            b.status = hours_span

    # Service options
    svc = await _attr(page, SERVICE_SELECTORS, "aria-label")
    if svc:
        b.service_options = svc.replace("Service options: ", "")

    # Coordinates and URL
    b.url = page.url
    b.latitude, b.longitude = coords_from_url(page.url)

    return b


# ── Scrolling ───────────────────────────────────────────────────────────────

async def scroll_listings(
    page: Page,
    target: int,
    config: ScraperConfig,
    on_event: EventCallback = None,
) -> list[str]:
    """Scroll the results feed and return the unique place URLs to extract.

    Returns a deduplicated list of ``/maps/place`` hrefs (in feed order, capped
    at ``target``). Returning stable hrefs — rather than positional locators —
    lets the caller re-find each card by URL, so opening one listing's detail
    panel can never shift which card the next click lands on.
    """
    prev_count = 0
    stale_cycles = 0
    # target <= 0 means unlimited: keep scrolling until Google says we've hit the
    # end of the list (or the feed stops growing).
    unlimited = target <= 0

    while True:
        # Scroll the actual results container. A page-level wheel can miss the
        # pane when Maps overlays/re-renders it, especially in headless mode.
        feed = page.locator(FEED)
        scrolled = False
        if await feed.count() > 0:
            try:
                await feed.first.evaluate("el => el.scrollBy(0, 5000)")
                scrolled = True
            except Exception:
                pass
        if not scrolled:
            try:
                article = page.locator('div[role="article"]').first
                await article.evaluate("""el => {
                    let node = el;
                    while (node && node !== document.body) {
                        if (node.scrollHeight > node.clientHeight) {
                            node.scrollBy(0, 5000);
                            return;
                        }
                        node = node.parentElement;
                    }
                    window.scrollBy(0, 5000);
                }""")
                scrolled = True
            except Exception:
                pass
        if not scrolled:
            await page.mouse.wheel(0, 5000)

        # Human-like wait between scrolls
        delay = human_delay(config.scroll_delay_min, config.scroll_delay_max)
        await page.wait_for_timeout(delay)

        current_count = await page.locator(LISTING).count()

        if not unlimited and current_count >= target:
            logger.info("Target reached: %d listings", current_count)
            break

        end_marker = page.get_by_text(END_TEXT)
        if await end_marker.count() > 0:
            logger.info("End of results: %d listings", current_count)
            break

        if current_count == prev_count:
            stale_cycles += 1
            if stale_cycles >= config.scroll_stale_limit:
                logger.info("Stopped (no new results after %d cycles): %d listings", stale_cycles, current_count)
                break
        else:
            stale_cycles = 0

        if current_count != prev_count:
            _emit(on_event, type="scroll", found=current_count, target=target)
        prev_count = current_count
        sys.stdout.write(f"\r  Scrolling... {current_count} listings")
        sys.stdout.flush()

    print()  # newline after progress

    # Collect place links scoped to the feed so detail-panel links can never
    # interfere, and dedupe by href so each business is opened exactly once.
    scope = FEED_LISTING if await page.locator(FEED).count() > 0 else LISTING
    anchors = await page.locator(scope).all()

    seen: set[str] = set()
    hrefs: list[str] = []
    sponsored = 0
    for anchor in anchors:
        try:
            href = await anchor.get_attribute("href")
        except Exception:
            href = None
        if not href:
            continue
        base = href.split("?")[0]
        if base in seen:
            continue

        # Filter out sponsored listings — they carry a "Sponsored" span nearby.
        try:
            parent = anchor.locator("xpath=..")
            is_sponsored = await parent.locator('span:has-text("Sponsored")').count() > 0
        except Exception:
            is_sponsored = False
        if is_sponsored:
            sponsored += 1
            continue

        seen.add(base)
        hrefs.append(href)
        if not unlimited and len(hrefs) >= target:
            break

    dupes = len(anchors) - len(hrefs) - sponsored
    logger.info(
        "Collected %d unique listings (%d duplicate, %d sponsored skipped)",
        len(hrefs), max(0, dupes), sponsored,
    )
    # Align the "found" counter with what will actually be extracted.
    _emit(on_event, type="scroll", found=len(hrefs), target=target)

    return hrefs


# ── Single listing extraction with retry ────────────────────────────────────

async def _extract_one(
    page: Page,
    href: str,
    index: int,
    total: int,
    config: ScraperConfig,
) -> Business | None:
    """Open a listing by its href and extract it. Returns None on failure."""

    @retry(
        max_attempts=config.max_retries,
        base_delay=config.retry_base_delay,
        max_delay=config.retry_max_delay,
        retryable=(Exception,),
    )
    async def _open_and_extract() -> Business:
        # Navigate straight to the place URL rather than hunting for its card in
        # the feed. Once a detail panel is open the feed is covered/re-rendered,
        # so its anchors stop being actionable and clicks hang until timeout.
        # Going directly is immune to that, to feed virtualisation, and to the
        # list scrolling back to the top between listings.
        await page.goto(href, timeout=LISTING_NAV_TIMEOUT_MS, wait_until="domcontentloaded")
        try:
            await page.wait_for_selector("h1", state="attached", timeout=8000)
        except PwTimeout:
            pass
        # Human-like delay after opening
        delay = human_delay(config.min_action_delay, config.max_action_delay)
        await page.wait_for_timeout(delay)
        if await detect_block(page):
            raise BlockDetected("Google served a captcha / unusual-traffic page")
        return await extract_business(page, config)

    try:
        b = await _open_and_extract()
        return b
    except RetryExhausted as e:
        logger.error("[%d/%d] Gave up after %d retries: %s", index, total, config.max_retries, e.last_error)
        if isinstance(e.last_error, BlockDetected):
            raise e.last_error
        if _is_network_navigation_error(e.last_error):
            # Do not silently skip the rest of a query during an outage. Let the
            # orchestrator verify host connectivity and requeue the whole query.
            raise e.last_error
        raise ListingExtractionError(
            f"listing {index}/{total} failed after {config.max_retries} attempts: {e.last_error}"
        ) from e


# ── Scrape one query ────────────────────────────────────────────────────────

async def scrape_query(
    page: Page,
    query: str,
    config: ScraperConfig,
    on_event: EventCallback = None,
) -> BusinessList:
    """Execute one search query and return all extracted businesses.

    Raises :class:`BlockDetected` if Google serves a captcha — the caller can
    then rotate proxies and retry.

    ``on_event`` is an optional callback that receives structured progress
    dictionaries (``{"type": "phase" | "scroll" | "item" | "query_done", ...}``)
    as the scrape unfolds. It defaults to ``None``, in which case the scrape
    behaves exactly as before.
    """
    results = BusinessList()

    _emit(on_event, type="phase", phase="searching", message=f'searching "{query}"', query=query)

    # Submit against the one visible combobox. Maps may retain hidden stale
    # inputs during rerenders, so a bare input[name=q] locator is unsafe.
    await submit_search(page, query)

    # Wait for listings to appear — try the feed/listing selector first,
    # fall back to h1 for single-result pages
    try:
        await page.wait_for_selector(f"{LISTING}, h1", timeout=20_000)
    except PwTimeout:
        if await detect_block(page):
            raise BlockDetected(f"blocked while searching '{query}'")

        # The form submission occasionally disappears during a Maps rerender.
        # Retry once through Google's stable search URL before classifying it.
        direct_url = f"https://www.google.com/maps/search/{quote(query, safe='')}"
        logger.warning("Result UI did not appear for %r; retrying via direct search URL", query)
        _emit(on_event, type="log", level="warn", message="result UI missing — retrying through direct Maps URL")
        await page.goto(direct_url, timeout=config.timeout_ms, wait_until="domcontentloaded")
        try:
            await page.wait_for_selector(f"{LISTING}, h1", timeout=20_000)
        except PwTimeout as e:
            if await detect_block(page):
                raise BlockDetected(f"blocked while searching '{query}'") from e
            empty = page.get_by_text("No results found", exact=False)
            if await empty.count() > 0:
                logger.info("Google explicitly reported no results for %r", query)
                _emit(on_event, type="query_done", count=0, message="Google explicitly reported no results")
                return results
            raise QueryLoadError(
                f"no listings, detail heading, empty-state, or block page appeared for {query!r}"
            ) from e

    await page.wait_for_timeout(config.page_load_wait)

    if await detect_block(page):
        raise BlockDetected(f"blocked after search '{query}'")

    # Single result — Google went straight to the detail panel
    if await page.locator(FEED).count() == 0 and await page.locator(LISTING).count() == 0:
        if await page.locator("h1").count() > 0:
            logger.info("Single result detected")
            _emit(on_event, type="phase", phase="extracting", total=1, message="extracting 1 listing")
            b = await extract_business(page, config)
            added = results.add(b)
            if b.is_valid:
                _emit(on_event, type="item", index=1, total=1, status="added" if added else "duplicate", business=b.to_dict())
            _emit(on_event, type="query_done", count=len(results))
            return results

    # Multiple results — scroll then extract each
    _emit(on_event, type="phase", phase="scrolling", message="scrolling the results feed")
    listings = await scroll_listings(page, config.max_results, config, on_event=on_event)
    total = len(listings)
    _emit(on_event, type="phase", phase="extracting", total=total, message=f"extracting {total} listings")

    for i, href in enumerate(listings):
        logger.info("[%d/%d] opening listing", i + 1, total)
        try:
            b = await asyncio.wait_for(
                _extract_one(page, href, i + 1, total, config),
                timeout=LISTING_EXTRACTION_TIMEOUT_SEC,
            )
        except BlockDetected:
            # A captcha is a whole-query failure — let the caller rotate proxy.
            raise
        except Exception as e:
            # A real network outage must pause and requeue the whole query, so
            # those propagate untouched. Every other per-listing failure — a dead
            # card, the extraction watchdog, an odd detail page — is isolated to
            # that one listing: record it and move on. One bad card must never
            # discard the rest of the query's results.
            if _is_network_navigation_error(e):
                raise
            if isinstance(e, asyncio.TimeoutError):
                logger.error(
                    "[%d/%d] listing extraction exceeded %ds: %s",
                    i + 1, total, LISTING_EXTRACTION_TIMEOUT_SEC, href,
                )
                print(f"  [{i + 1}/{total}] error: extraction timed out")
                _emit(on_event, type="item", index=i + 1, total=total, status="error",
                      error=f"listing timed out after {LISTING_EXTRACTION_TIMEOUT_SEC}s")
            else:
                logger.warning("[%d/%d] listing skipped after failure: %s", i + 1, total, e)
                print(f"  [{i + 1}/{total}] error: {type(e).__name__}")
                _emit(on_event, type="item", index=i + 1, total=total, status="error",
                      error=f"{type(e).__name__}: {e}")
            continue
        if b is None:
            print(f"  [{i + 1}/{total}] error: extraction failed")
            _emit(on_event, type="item", index=i + 1, total=total, status="error")
            continue

        if b.is_valid:
            added = results.add(b)
            tag = "+" if added else "skip (dup)"
            print(f"  [{i + 1}/{total}] {tag}: {b.name}")
            _emit(
                on_event,
                type="item",
                index=i + 1,
                total=total,
                status="added" if added else "duplicate",
                business=b.to_dict(),
            )
        else:
            # A listing that loads but yields no name is a dead card, not a query
            # failure — skip it and keep going with the rest.
            print(f"  [{i + 1}/{total}] skip: no name found")
            _emit(on_event, type="item", index=i + 1, total=total, status="invalid")

    _emit(on_event, type="query_done", count=len(results))
    return results
