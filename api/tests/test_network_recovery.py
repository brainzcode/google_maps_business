from __future__ import annotations

import pytest

from api import service


class _Job:
    def __init__(self):
        self.events = []

    def emit(self, event):
        self.events.append(event)


def test_network_error_classification():
    assert service._looks_like_network_error(Exception("net::ERR_INTERNET_DISCONNECTED"))
    assert service._looks_like_network_error(Exception("net::ERR_TIMED_OUT"))
    assert not service._looks_like_network_error(Exception("strict mode violation: 2 elements"))


@pytest.mark.asyncio
async def test_wait_for_internet_resumes_and_reports(monkeypatch):
    states = iter((False, False, True))

    async def available():
        return next(states)

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(service, "_internet_available", available)
    monkeypatch.setattr(service.asyncio, "sleep", no_sleep)
    job = _Job()

    await service._wait_for_internet(job, worker_id=3)

    assert job.events[0]["phase"] == "waiting_network"
    assert any("internet restored" in event.get("message", "") for event in job.events)
    assert job.events[-1]["phase"] == "scraping"
