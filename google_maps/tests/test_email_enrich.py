"""Tests for the async enrichment orchestration.

Network is always mocked — a dict of ``url -> html`` (or a callable) stands in
for the fetcher, so these tests are deterministic and fast. They lock in the
behaviours that matter for correctness and speed: fetch-once-per-domain,
concurrency bounding, per-site failure isolation, scheme fallback, antibot
escalation, the contact-page budget, and skip semantics.
"""

from __future__ import annotations

import asyncio

import pytest

from google_maps.email_enrich import (
    BrowserFetcher,
    EnrichSummary,
    FetchResult,
    HttpFetcher,
    SiteEmailResult,
    enrich_one,
    enrich_rows,
    normalize_website,
)


class DictFetcher:
    """A fetcher backed by a ``url -> html`` map, recording every call."""

    def __init__(self, pages: dict[str, str], *, blocked: set[str] | None = None):
        self.pages = pages
        self.blocked = blocked or set()
        self.calls: list[str] = []
        self.concurrent = 0
        self.max_concurrent = 0

    async def fetch(self, url: str) -> FetchResult:
        self.calls.append(url)
        self.concurrent += 1
        self.max_concurrent = max(self.max_concurrent, self.concurrent)
        try:
            await asyncio.sleep(0)  # yield so concurrency can actually overlap
            if url in self.blocked:
                return FetchResult(url, 403, "", "blocked", blocked=True)
            if url in self.pages:
                return FetchResult(url, 200, self.pages[url])
            return FetchResult(url, 404, "", "not found")
        finally:
            self.concurrent -= 1


# ── normalize_website ────────────────────────────────────────────────────────

class TestNormalizeWebsite:
    @pytest.mark.parametrize("raw,expected", [
        ("https://acme.com", "https://acme.com"),
        ("http://acme.com", "http://acme.com"),
        ("acme.com", "https://acme.com"),
        ("www.acme.com/contact", "https://www.acme.com/contact"),
        ("  acme.com  ", "https://acme.com"),
        ("", ""),
        ("not a url", "https://not"),   # first token; host present so fetchable-ish
    ])
    def test_normalize(self, raw, expected):
        assert normalize_website(raw) == expected


# ── enrich_one ───────────────────────────────────────────────────────────────

class TestEnrichOne:
    @pytest.mark.asyncio
    async def test_email_on_homepage(self):
        f = DictFetcher({"https://acme.com": '<a href="mailto:info@acme.com">e</a>'})
        res = await enrich_one("acme.com", f)
        assert res.status == "found"
        assert res.best_email == "info@acme.com"
        assert res.pages_fetched == 1
        assert f.calls == ["https://acme.com"]

    @pytest.mark.asyncio
    async def test_falls_through_to_contact_page(self):
        f = DictFetcher({
            "https://acme.com": '<a href="/contact">Contact</a>',
            "https://acme.com/contact": "reach us: owner@acme.com",
        })
        res = await enrich_one("https://acme.com", f)
        assert res.best_email == "owner@acme.com"
        assert res.source_url == "https://acme.com/contact"
        assert res.pages_fetched == 2

    @pytest.mark.asyncio
    async def test_page_budget_capped(self):
        # Homepage links to 5 contact pages but max_pages=3 → homepage + 2 only.
        links = "".join(f'<a href="/contact{i}">contact</a>' for i in range(5))
        f = DictFetcher({"https://acme.com": links})  # contact pages all 404
        res = await enrich_one("https://acme.com", f, max_pages=3)
        assert res.status == "none"
        assert res.pages_fetched == 3

    @pytest.mark.asyncio
    async def test_scheme_fallback_to_http(self):
        # https version not present (404), http version has the email.
        f = DictFetcher({"http://acme.com": "info@acme.com"})
        res = await enrich_one("https://acme.com", f)
        assert res.best_email == "info@acme.com"
        assert "https://acme.com" in f.calls and "http://acme.com" in f.calls

    @pytest.mark.asyncio
    async def test_unusable_url_is_error(self):
        f = DictFetcher({})
        res = await enrich_one("", f)
        assert res.status == "error"
        assert f.calls == []

    @pytest.mark.asyncio
    async def test_blocked_without_fallback(self):
        f = DictFetcher({"https://acme.com": "info@acme.com"}, blocked={"https://acme.com", "http://acme.com"})
        res = await enrich_one("acme.com", f)
        assert res.status == "blocked"

    @pytest.mark.asyncio
    async def test_blocked_then_fallback_clears(self):
        primary = DictFetcher({}, blocked={"https://acme.com", "http://acme.com"})
        fallback = DictFetcher({"https://acme.com": "owner@acme.com"})
        res = await enrich_one("acme.com", primary, fallback=fallback)
        assert res.status == "found"
        assert res.best_email == "owner@acme.com"
        assert fallback.calls  # escalation actually happened


# ── enrich_rows ──────────────────────────────────────────────────────────────

class TestEnrichRows:
    @pytest.mark.asyncio
    async def test_fetches_each_domain_once(self):
        # Three businesses share one domain (multi-location firm).
        rows = [
            {"id": 1, "website": "https://acme.com/loc1", "email": ""},
            {"id": 2, "website": "https://acme.com/loc2", "email": ""},
            {"id": 3, "website": "https://acme.com/loc3", "email": ""},
        ]
        f = DictFetcher({
            "https://acme.com/loc1": "info@acme.com",
            "https://acme.com/loc2": "info@acme.com",
            "https://acme.com/loc3": "info@acme.com",
        })
        applied: dict[int, str] = {}
        summary = await enrich_rows(
            rows, fetcher=f, on_result=lambda row, res: applied.__setitem__(row["id"], res.best_email)
        )
        # Only the first row's URL was fetched; the result was shared.
        assert f.calls == ["https://acme.com/loc1"]
        assert summary.domains == 1
        assert summary.targeted == 3
        assert summary.found == 3
        assert applied == {1: "info@acme.com", 2: "info@acme.com", 3: "info@acme.com"}

    @pytest.mark.asyncio
    async def test_concurrency_is_bounded(self):
        rows = [{"id": i, "website": f"https://site{i}.com", "email": ""} for i in range(12)]
        pages = {f"https://site{i}.com": "info@x.com" for i in range(12)}
        f = DictFetcher(pages)
        await enrich_rows(rows, fetcher=f, concurrency=4)
        assert f.max_concurrent <= 4
        assert len(f.calls) == 12

    @pytest.mark.asyncio
    async def test_skips_rows_with_existing_email(self):
        rows = [
            {"id": 1, "website": "https://a.com", "email": "already@a.com"},
            {"id": 2, "website": "https://b.com", "email": ""},
        ]
        f = DictFetcher({"https://b.com": "info@b.com"})
        summary = await enrich_rows(rows, fetcher=f)
        assert summary.skipped == 1
        assert summary.targeted == 1
        assert f.calls == ["https://b.com"]

    @pytest.mark.asyncio
    async def test_force_reprocesses_existing_email(self):
        rows = [{"id": 1, "website": "https://a.com", "email": "old@a.com"}]
        f = DictFetcher({"https://a.com": "new@a.com"})
        summary = await enrich_rows(rows, fetcher=f, force=True)
        assert summary.targeted == 1
        assert summary.skipped == 0

    @pytest.mark.asyncio
    async def test_skips_rows_without_website(self):
        rows = [{"id": 1, "website": "", "email": ""}]
        f = DictFetcher({})
        summary = await enrich_rows(rows, fetcher=f)
        assert summary.skipped == 1
        assert summary.targeted == 0
        assert f.calls == []

    @pytest.mark.asyncio
    async def test_one_bad_site_does_not_sink_the_pass(self):
        class Boom(DictFetcher):
            async def fetch(self, url: str) -> FetchResult:
                if "boom" in url:
                    raise RuntimeError("connection reset")
                return await super().fetch(url)

        rows = [
            {"id": 1, "website": "https://good.com", "email": ""},
            {"id": 2, "website": "https://boom.com", "email": ""},
            {"id": 3, "website": "https://alsogood.com", "email": ""},
        ]
        f = Boom({"https://good.com": "a@good.com", "https://alsogood.com": "b@alsogood.com"})
        results: dict[int, SiteEmailResult] = {}
        summary = await enrich_rows(rows, fetcher=f, on_result=lambda row, res: results.__setitem__(row["id"], res))
        assert summary.found == 2
        assert summary.errors == 1
        assert results[1].best_email == "a@good.com"
        assert results[2].status == "error"
        assert results[3].best_email == "b@alsogood.com"

    @pytest.mark.asyncio
    async def test_empty_input(self):
        summary = await enrich_rows([], fetcher=DictFetcher({}))
        assert summary == EnrichSummary(total_rows=0)


# ── Default HTTP fetcher decode helper (no network) ──────────────────────────

class TestHttpFetcherDecode:
    def test_plain(self):
        assert HttpFetcher._decode(b"<html>hi</html>", "") == "<html>hi</html>"

    def test_gzip(self):
        import gzip
        blob = gzip.compress(b"info@acme.com")
        assert HttpFetcher._decode(blob, "gzip") == "info@acme.com"

    def test_deflate(self):
        import zlib
        blob = zlib.compress(b"info@acme.com")
        assert HttpFetcher._decode(blob, "deflate") == "info@acme.com"


class TestBrowserFetcherEscalation:
    """BrowserFetcher only needs a context-like object with new_page()."""

    @pytest.mark.asyncio
    async def test_renders_and_extracts(self):
        class FakePage:
            async def goto(self, url, **kw):
                return type("Resp", (), {"status": 200})()

            async def content(self):
                return "owner@rendered.com"

            async def close(self):
                pass

        class FakeContext:
            async def new_page(self):
                return FakePage()

        res = await BrowserFetcher(FakeContext()).fetch("https://acme.com")
        assert res.ok
        assert "owner@rendered.com" in res.html
