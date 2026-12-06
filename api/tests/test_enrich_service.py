"""Service-level tests for the enrichment glue: DB in, DB + events out.

Network is mocked with a dict-backed fetcher; the real wiring under test is
``service.enrich_job`` — reading websites from SQLite, running the pass, writing
the best email back, reconciling the stat, and emitting ``email`` events.
"""

from __future__ import annotations

import asyncio

import pytest

from api import db, service
from api.jobs import Job
from google_maps.email_enrich import FetchResult


class DictFetcher:
    def __init__(self, pages: dict[str, str]):
        self.pages = pages
        self.calls: list[str] = []

    async def fetch(self, url: str) -> FetchResult:
        self.calls.append(url)
        await asyncio.sleep(0)
        if url in self.pages:
            return FetchResult(url, 200, self.pages[url])
        return FetchResult(url, 404, "", "not found")


@pytest.fixture
def isolated_db(tmp_path, monkeypatch):
    db.close()
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "pindrop-test.db")
    yield
    db.close()


def biz(name, website, email="", url=None):
    return {"name": name, "website": website, "email": email,
            "url": url or f"https://maps/{name}"}


@pytest.mark.asyncio
async def test_enrich_job_writes_emails_and_stat(isolated_db):
    job = Job({"queries": ["q1"]}, job_id="job")
    db.record_result("job", "q1", biz("Acme", "https://acme.com"))
    db.record_result("job", "q1", biz("Bakery", "https://bakery.com"))
    db.record_result("job", "q1", biz("NoSite", ""))

    fetcher = DictFetcher({
        "https://acme.com": '<a href="mailto:info@acme.com">e</a>',
        "https://bakery.com": "say hi: owner@bakery.com",
    })

    events: list[dict] = []
    job._subscribers.append(_Collector(events))

    summary = await service.enrich_job(job, fetcher=fetcher)

    assert summary["found"] == 2
    assert summary["targeted"] == 2

    results = {r["name"]: r for r in db.fetch_results("job")}
    assert results["Acme"]["email"] == "info@acme.com"
    assert results["Bakery"]["email"] == "owner@bakery.com"
    assert results["NoSite"]["email"] == ""  # untouched

    # Stat reconciled from SQL and reflected in the job.
    assert db.count_with_email("job") == 2
    assert job.stats["with_email"] == 2

    # A phase event and per-business found events were emitted.
    assert any(e.get("type") == "phase" and e.get("phase") == "enriching" for e in events)
    found = [e for e in events if e.get("type") == "email" and e.get("status") == "found"]
    assert len(found) == 2


@pytest.mark.asyncio
async def test_enrich_job_skips_when_nothing_to_do(isolated_db):
    job = Job({"queries": ["q1"]}, job_id="job")
    db.record_result("job", "q1", biz("HasEmail", "https://x.com", email="already@x.com"))

    fetcher = DictFetcher({"https://x.com": "other@x.com"})
    summary = await service.enrich_job(job, fetcher=fetcher)

    assert summary == {"targeted": 0, "found": 0, "domains": 0}
    assert fetcher.calls == []  # never fetched
    # Existing email preserved.
    assert db.fetch_results("job")[0]["email"] == "already@x.com"


@pytest.mark.asyncio
async def test_enrich_job_force_reprocesses(isolated_db):
    job = Job({"queries": ["q1"]}, job_id="job")
    db.record_result("job", "q1", biz("HasEmail", "https://x.com", email="old@x.com"))

    fetcher = DictFetcher({"https://x.com": "new@x.com"})
    summary = await service.enrich_job(job, force=True, fetcher=fetcher)

    assert summary["targeted"] == 1
    assert db.fetch_results("job")[0]["email"] == "new@x.com"


@pytest.mark.asyncio
async def test_maybe_enrich_is_noop_without_flag(isolated_db):
    job = Job({"queries": ["q1"]}, job_id="job")
    db.record_result("job", "q1", biz("Acme", "https://acme.com"))
    # No enrich_emails flag → _maybe_enrich returns without touching anything.
    await service._maybe_enrich(job)
    assert db.count_with_email("job") == 0


class _Collector:
    """Minimal SSE subscriber stand-in that records broadcasts."""

    def __init__(self, sink: list[dict]):
        self.sink = sink

    def put_nowait(self, event: dict) -> None:
        self.sink.append(event)
