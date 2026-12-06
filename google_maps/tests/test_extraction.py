"""Regression tests for the listing-collection and click-by-href extraction.

These lock down the fix for the duplicate-results bug: place links in the open
detail panel used to inflate/reorder a positional (nth-based) collection, so the
same business got clicked repeatedly and deduped away. Collection is now scoped
to the feed and keyed by href, so each unique place is opened exactly once —
regardless of how the raw page-wide link count churns.
"""

from __future__ import annotations

import pytest

from google_maps import scraper
from google_maps.config import ScraperConfig
from google_maps.models import Business
from google_maps.scraper import (
    FEED,
    FEED_LISTING,
    LISTING,
    _extract_one,
    scroll_listings,
)

PLACE = "https://www.google.com/maps/place"


# ── minimal async Playwright surface ─────────────────────────────────────────

class _Counter:
    def __init__(self, c): self._c = c
    async def count(self): return self._c


class _Parent:
    def __init__(self, sponsored): self._sponsored = sponsored
    def locator(self, sel): return _Counter(1 if self._sponsored else 0)


class _Anchor:
    def __init__(self, href, sponsored=False): self._href, self._sponsored = href, sponsored
    async def get_attribute(self, name): return self._href if name == "href" else None
    def locator(self, sel): return _Parent(self._sponsored)


class _Loc:
    def __init__(self, count=0, all_items=None):
        self._count, self._all, self.evaluated = count, all_items or [], []
    @property
    def first(self): return self
    async def count(self): return self._count
    async def hover(self): pass
    async def all(self): return self._all
    async def evaluate(self, script): self.evaluated.append(script)


class _Mouse:
    async def wheel(self, x, y): pass


class _ScrollPage:
    """A page whose raw LISTING count is deliberately inflated (as the detail
    panel would do) to prove it no longer affects collection."""

    def __init__(self, anchors, raw_listing_count):
        self._anchors = anchors
        self._raw = raw_listing_count
        self.feed = _Loc(count=1)
        self.mouse = _Mouse()

    def locator(self, sel):
        if sel == FEED:
            return self.feed
        if sel == LISTING:
            return _Loc(count=self._raw)
        if sel == FEED_LISTING:
            return _Loc(count=len(self._anchors), all_items=self._anchors)
        return _Loc(count=0)

    def get_by_text(self, text): return _Loc(count=0)
    async def wait_for_timeout(self, ms): pass


@pytest.mark.asyncio
async def test_scroll_listings_dedupes_and_scopes_to_feed():
    anchors = [
        _Anchor(f"{PLACE}/A"), _Anchor(f"{PLACE}/A"),            # exact duplicate
        _Anchor(f"{PLACE}/B?hl=en"), _Anchor(f"{PLACE}/B?x=2"),  # same base, diff query
        _Anchor(f"{PLACE}/S", sponsored=True),                   # sponsored -> skipped
        _Anchor(f"{PLACE}/C"),
        _Anchor(f"{PLACE}/A"),                                   # duplicate again
    ]
    # raw page-wide count is huge; must not influence the result
    page = _ScrollPage(anchors, raw_listing_count=500)
    hrefs = await scroll_listings(page, target=50, config=ScraperConfig(max_results=50))

    assert hrefs == [f"{PLACE}/A", f"{PLACE}/B?hl=en", f"{PLACE}/C"]
    assert all("/S" not in h for h in hrefs)  # sponsored excluded
    assert page.feed.evaluated  # the feed itself, not the document, was scrolled


@pytest.mark.asyncio
async def test_scroll_listings_respects_target_cap():
    anchors = [_Anchor(f"{PLACE}/{i}") for i in range(10)]
    hrefs = await scroll_listings(
        _ScrollPage(anchors, raw_listing_count=10), target=4, config=ScraperConfig(max_results=50)
    )
    assert len(hrefs) == 4


# ── _extract_one navigates straight to the place URL ─────────────────────────
# Clicking the feed card is unreliable: once a detail panel opens the feed is
# covered/re-rendered and its anchors stop being actionable, so clicks hang
# until timeout. Navigating directly sidesteps that entirely.

class _NavPage:
    def __init__(self): self.visited, self.url = [], ""
    async def goto(self, url, **kwargs):
        self.visited.append((url, kwargs))
        self.url = url
    async def wait_for_selector(self, *a, **k): pass
    async def wait_for_timeout(self, ms): pass


@pytest.mark.asyncio
async def test_extract_one_navigates_to_requested_href(monkeypatch):
    async def fake_extract(page, config): return Business(name="Biz", url=page.url)
    async def fake_block(page): return False
    monkeypatch.setattr(scraper, "extract_business", fake_extract)
    monkeypatch.setattr(scraper, "detect_block", fake_block)

    page = _NavPage()
    biz = await _extract_one(page, f"{PLACE}/TARGET", index=1, total=3, config=ScraperConfig())

    assert [u for u, _ in page.visited] == [f"{PLACE}/TARGET"]  # one nav, the right one
    assert biz is not None and biz.url == f"{PLACE}/TARGET"


@pytest.mark.asyncio
async def test_extract_one_uses_a_bounded_navigation_timeout(monkeypatch):
    """A slow listing must fail fast rather than burn the whole retry budget."""
    async def fake_extract(page, config): return Business(name="Biz", url=page.url)
    async def fake_block(page): return False
    monkeypatch.setattr(scraper, "extract_business", fake_extract)
    monkeypatch.setattr(scraper, "detect_block", fake_block)

    page = _NavPage()
    await _extract_one(page, f"{PLACE}/X", index=1, total=1, config=ScraperConfig())

    _, kwargs = page.visited[0]
    assert kwargs["timeout"] == scraper.LISTING_NAV_TIMEOUT_MS
    assert kwargs["wait_until"] == "domcontentloaded"
