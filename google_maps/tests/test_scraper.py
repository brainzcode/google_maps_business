"""Tests for pure-Python pieces of google_maps.scraper.

The async page-interaction code is covered by smoke-testing against a live
Maps page (see README). Here we lock down the constants, selectors and the
block-detection heuristic that are unit-testable without a browser.
"""

from __future__ import annotations

import pytest

from google_maps import scraper
from google_maps.config import ScraperConfig
from google_maps.models import Business
from google_maps.scraper import (
    BlockDetected,
    CATEGORY_SELECTORS,
    END_TEXT,
    FEED,
    FIELD_SELECTORS,
    HOURS_SELECTORS,
    LISTING,
    ListingExtractionError,
    NAME_SELECTORS,
    RATING_SELECTORS,
    REVIEW_SELECTORS,
    SEARCHBOX,
    SERVICE_SELECTORS,
    _BLOCK_MARKERS,
    detect_block,
    scrape_query,
    submit_search,
)


class TestSelectors:
    def test_listing_targets_place_links(self):
        assert "/maps/place" in LISTING
        assert LISTING.startswith("a[")

    def test_feed_role(self):
        assert 'role="feed"' in FEED

    def test_searchbox_name_attr(self):
        assert 'name="q"' in SEARCHBOX
        assert 'role="combobox"' in SEARCHBOX
        assert ":visible" in SEARCHBOX

    def test_end_text_not_empty(self):
        assert END_TEXT
        assert "end" in END_TEXT.lower()

    def test_field_selectors_have_fallbacks(self):
        for field, sels in FIELD_SELECTORS.items():
            assert len(sels) >= 1, f"{field} has no selectors"

    def test_selector_lists_non_empty(self):
        for lst in (
            NAME_SELECTORS,
            CATEGORY_SELECTORS,
            RATING_SELECTORS,
            REVIEW_SELECTORS,
            HOURS_SELECTORS,
            SERVICE_SELECTORS,
        ):
            assert isinstance(lst, list) and lst


class _SearchBox:
    def __init__(self):
        self.calls = []

    @property
    def first(self):
        return self

    async def wait_for(self, **kwargs):
        self.calls.append(("wait_for", kwargs))

    async def fill(self, value):
        self.calls.append(("fill", value))

    async def press(self, key):
        self.calls.append(("press", key))


class _SearchPage:
    def __init__(self):
        self.box = _SearchBox()
        self.selector = None

    def locator(self, selector):
        self.selector = selector
        return self.box

    async def wait_for_timeout(self, ms):
        pass


@pytest.mark.asyncio
async def test_submit_search_targets_visible_combobox_and_presses_it(monkeypatch):
    monkeypatch.setattr(scraper, "human_delay", lambda *_: 0)
    page = _SearchPage()

    await submit_search(page, "Personal Injury Lawyers in NY 13662")

    assert page.selector == SEARCHBOX
    assert ("fill", "Personal Injury Lawyers in NY 13662") in page.box.calls
    assert page.box.calls[-1] == ("press", "Enter")


class TestBlockDetected:
    def test_is_exception(self):
        assert issubclass(BlockDetected, Exception)

    def test_message_passthrough(self):
        err = BlockDetected("captcha served")
        assert "captcha" in str(err)


class TestBlockMarkers:
    def test_known_markers_present(self):
        assert any("unusual traffic" in m for m in _BLOCK_MARKERS)
        assert any("recaptcha" in m for m in _BLOCK_MARKERS)
        assert any("/sorry/" in m for m in _BLOCK_MARKERS)

    def test_markers_lowercase(self):
        for m in _BLOCK_MARKERS:
            assert m == m.lower()


class _FakePage:
    """Minimal Page stand-in for testing detect_block without a browser."""

    def __init__(self, url: str = "https://maps.google.com", html: str = ""):
        self.url = url
        self._html = html

    async def content(self) -> str:
        return self._html


class TestDetectBlock:
    @pytest.mark.asyncio
    async def test_clean_page_is_not_blocked(self):
        page = _FakePage(html="<html><body>Google Maps</body></html>")
        assert await detect_block(page) is False

    @pytest.mark.asyncio
    async def test_url_sorry_triggers(self):
        page = _FakePage(url="https://www.google.com/sorry/index?continue=...")
        assert await detect_block(page) is True

    @pytest.mark.asyncio
    async def test_recaptcha_in_body_triggers(self):
        page = _FakePage(html='<html><body><div class="g-recaptcha"></div></body></html>')
        assert await detect_block(page) is True

    @pytest.mark.asyncio
    async def test_unusual_traffic_phrase_triggers(self):
        page = _FakePage(
            html="<html>Our systems have detected unusual traffic from your computer network.</html>"
        )
        assert await detect_block(page) is True

    @pytest.mark.asyncio
    async def test_content_failure_is_not_block(self):
        class BrokenPage:
            url = "https://maps.google.com"

            async def content(self):
                raise RuntimeError("disconnected")

        assert await detect_block(BrokenPage()) is False


# ── scrape_query extraction loop: per-listing failure isolation ──────────────


class _Locator:
    def __init__(self, count: int):
        self._count = count

    async def count(self) -> int:
        return self._count


class _LoopPage:
    """Minimal page that drives scrape_query into the multi-result extract loop.

    A non-empty feed makes the single-result short-circuit fall through, so the
    scrape reaches the per-listing loop we care about.
    """

    url = "https://www.google.com/maps"

    def locator(self, selector):
        return _Locator(1)

    async def wait_for_selector(self, *args, **kwargs):
        return None

    async def wait_for_timeout(self, *args, **kwargs):
        return None


@pytest.fixture
def loop_env(monkeypatch):
    """Stub out search/scroll/block so a test controls only per-listing outcomes."""
    async def _noop(*args, **kwargs):
        return None

    async def _no_block(page):
        return False

    monkeypatch.setattr(scraper, "submit_search", _noop)
    monkeypatch.setattr(scraper, "detect_block", _no_block)

    def set_listings(hrefs, extract):
        async def _scroll(page, target, config, on_event=None):
            return list(hrefs)

        async def _extract(page, href, index, total, config):
            return extract(href)

        monkeypatch.setattr(scraper, "scroll_listings", _scroll)
        monkeypatch.setattr(scraper, "_extract_one", _extract)

    return set_listings


@pytest.mark.asyncio
async def test_bad_listing_does_not_discard_the_rest(loop_env):
    """A dead card, an unnamed card, and a failed extraction are each skipped —
    the surrounding good listings still come back."""
    def extract(href):
        if href == "boom":
            raise ListingExtractionError("listing failed after 3 attempts: weird DOM")
        if href == "noname":
            return Business(name="")  # loaded but nothing extractable
        return Business(name=f"Biz {href}", url=f"https://maps/{href}")

    loop_env(["a", "boom", "noname", "b"], extract)

    events: list[dict] = []
    result = await scrape_query(_LoopPage(), "q", ScraperConfig(), on_event=events.append)

    assert [b.name for b in result.businesses] == ["Biz a", "Biz b"]

    items = [e for e in events if e.get("type") == "item"]
    statuses = [e.get("status") for e in items]
    assert statuses.count("added") == 2
    assert "error" in statuses      # the failed extraction
    assert "invalid" in statuses    # the unnamed card
    assert events[-1]["type"] == "query_done"
    assert events[-1]["count"] == 2


@pytest.mark.asyncio
async def test_block_still_aborts_the_query(loop_env):
    """A captcha must propagate so the caller can rotate proxy — never skipped."""
    def extract(href):
        if href == "block":
            raise BlockDetected("captcha served")
        return Business(name=f"Biz {href}")

    loop_env(["a", "block", "b"], extract)

    with pytest.raises(BlockDetected):
        await scrape_query(_LoopPage(), "q", ScraperConfig())


@pytest.mark.asyncio
async def test_network_outage_still_aborts_the_query(loop_env):
    """A genuine network error must propagate so the whole query is requeued,
    rather than being silently skipped listing by listing."""
    def extract(href):
        if href == "net":
            raise RuntimeError("net::ERR_INTERNET_DISCONNECTED at https://maps/net")
        return Business(name=f"Biz {href}")

    loop_env(["a", "net", "b"], extract)

    with pytest.raises(RuntimeError, match="ERR_INTERNET_DISCONNECTED"):
        await scrape_query(_LoopPage(), "q", ScraperConfig())
