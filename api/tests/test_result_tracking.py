from __future__ import annotations

import pytest

from api import db
from api.jobs import Job


@pytest.fixture
def isolated_db(tmp_path, monkeypatch):
    db.close()
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "pindrop-test.db")
    yield
    db.close()


def business(name: str = "Syracuse Injury Law") -> dict:
    return {
        "name": name,
        "address": "1 Main St",
        "url": "https://www.google.com/maps/place/syracuse-injury-law?entry=ttu",
    }


def test_canonical_result_keeps_each_query_sighting(isolated_db):
    db.create_job("probe", {}, True, ["ZIP 13202", "ZIP 13204"], 0)

    assert db.record_result("probe", "ZIP 13202", business()) == (True, True)
    assert db.record_result("probe", "ZIP 13204", business()) == (False, True)
    assert db.record_result("probe", "ZIP 13204", business()) == (False, False)

    assert db.count_results("probe") == 1
    assert db.count_query_sightings("probe") == 2


def test_job_counts_sightings_per_query_and_leads_per_job(isolated_db):
    job = Job({"queries": ["ZIP 13202", "ZIP 13204"]}, job_id="job")

    for query in job.query_list:
        job.emit({
            "type": "item", "query": query, "index": 1,
            "status": "added", "business": business(),
        })
        job.emit({"type": "query_done", "query": query, "count": 1})
        job.set_query_status(query, "done")

    assert job.count == 1
    assert job.queries["ZIP 13202"]["count"] == 1
    assert job.queries["ZIP 13204"]["count"] == 1
    assert job.queries["ZIP 13204"]["duplicates"] == 1
    assert db.count_query_sightings("job") == 2


def test_second_query_done_persists_recovered_zero_retry(isolated_db):
    job = Job({"queries": ["ZIP 13202", "ZIP 13204"]}, job_id="retry")
    query = "ZIP 13202"

    job.emit({"type": "query_done", "query": query, "count": 0})
    job.emit({
        "type": "item", "query": query, "index": 1,
        "status": "added", "business": business(),
    })
    job.emit({"type": "query_done", "query": query, "count": 1})
    job.set_query_status(query, "done")

    stored = {row["query"]: row for row in db.get_queries("retry")}[query]
    assert stored["status"] == "done"
    assert stored["count"] == 1
    assert stored["succeeded"] == 1


def test_query_done_attempt_is_not_terminal_until_worker_accepts_it(isolated_db):
    job = Job({"queries": ["ZIP 13202", "ZIP 13204"]}, job_id="attempt")
    query = "ZIP 13202"

    job.set_query_status(query, "running")
    job.emit({"type": "query_done", "query": query, "count": 0})

    assert job.queries[query]["status"] == "running"
    assert job.queries_done == 0


def test_attempt_and_failure_reason_survive_restart(isolated_db):
    job = Job({"queries": ["ZIP 13613", "ZIP 13614"]}, job_id="diagnostic")
    query = "ZIP 13613"

    job.set_query_status(
        query, "queued", attempt=2,
        last_error="network/interaction failed: Error: net::ERR_TIMED_OUT",
    )

    restored = Job.from_db(db.get_job("diagnostic"))
    assert restored.queries[query]["attempts"] == 2
    assert "ERR_TIMED_OUT" in restored.queries[query]["last_error"]


def test_query_local_count_cannot_override_live_unique_saved_total(isolated_db):
    job = Job({"queries": ["ZIP 13613", "ZIP 13614"]}, job_id="live-count")
    subscriber = job.subscribe()
    query = "ZIP 13613"
    job.emit({
        "type": "item", "query": query, "index": 1,
        "status": "added", "business": business(),
    })
    subscriber.get_nowait()

    job.emit({"type": "query_done", "query": query, "count": 99})
    event = subscriber.get_nowait()

    assert event["count"] == 1
