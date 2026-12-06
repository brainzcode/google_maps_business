"""Pydantic request/response models for the pindrop API."""

from __future__ import annotations

import re
from typing import Optional

from pydantic import BaseModel, Field, field_validator, model_validator

from google_maps.proxy import parse_proxy_string

# Batch runs a pool of workers (one per proxy) over a shared queue, so the query
# list is not bounded by the proxy count. The cap is just a sanity limit.
MAX_BATCH_QUERIES = 5000


def _normalise_center(v: Optional[str]) -> Optional[str]:
    """Validate a 'lat,lng' string and return it normalised, or None."""
    if v is None or not v.strip():
        return None
    v = v.strip()
    if not re.fullmatch(r"-?\d+(\.\d+)?\s*,\s*-?\d+(\.\d+)?", v):
        raise ValueError("center must be 'lat,lng', e.g. '40.71,-74.00'")
    lat_s, lng_s = (p.strip() for p in v.split(","))
    lat, lng = float(lat_s), float(lng_s)
    if not (-90 <= lat <= 90) or not (-180 <= lng <= 180):
        raise ValueError("center coordinates out of range")
    return f"{lat},{lng}"


class ScrapeRequest(BaseModel):
    """Parameters accepted by ``POST /api/scrape``.

    Everything except ``query`` has a sensible default so the frontend can send
    the bare minimum and still get a good scrape.
    """

    query: str = Field(..., min_length=1, max_length=200, description="search phrase, e.g. 'plumbers in Chicago'")
    max_results: int = Field(50, ge=0, description="max businesses per query; 0 = unlimited")
    zoom: int = Field(14, ge=1, le=21, description="map zoom level")
    center: Optional[str] = Field(None, description="optional 'lat,lng' to centre the map before searching")
    lang: str = Field("en", min_length=2, max_length=10, description="browser locale")
    headless: bool = Field(True, description="run the browser without a visible window")
    proxy: Optional[str] = Field(None, description="optional proxy, e.g. 'http://user:pass@host:port'")

    @field_validator("query", "lang")
    @classmethod
    def _strip(cls, v: str) -> str:
        return v.strip()

    @field_validator("center")
    @classmethod
    def _validate_center(cls, v: Optional[str]) -> Optional[str]:
        return _normalise_center(v)

    @field_validator("proxy")
    @classmethod
    def _blank_proxy_to_none(cls, v: Optional[str]) -> Optional[str]:
        if v is None or not v.strip():
            return None
        return v.strip()


class BatchScrapeRequest(BaseModel):
    """Parameters accepted by ``POST /api/scrape/batch``.

    Runs a pool of workers — one browser per proxy — draining a shared queue of
    queries, so any number of proxies can process any number of queries. At
    least one proxy is required: parallel Maps searches from a single bare IP
    get blocked almost immediately.
    """

    queries: list[str] = Field(..., description="one search phrase per query")
    proxies: list[str] = Field(..., description="proxy pool; one worker runs per proxy")
    max_results: int = Field(50, ge=0, description="max businesses per query; 0 = unlimited")
    zoom: int = Field(14, ge=1, le=21)
    center: Optional[str] = Field(None)
    lang: str = Field("en", min_length=2, max_length=10)
    headless: bool = Field(True)
    query_delay_min: Optional[int] = Field(None, ge=0, le=600_000, description="min ms a worker waits between queries")
    query_delay_max: Optional[int] = Field(None, ge=0, le=600_000, description="max ms a worker waits between queries")
    max_query_attempts: Optional[int] = Field(None, ge=1, le=10, description="attempts per query before giving up")
    retry_cooldown_sec: Optional[float] = Field(None, ge=0, le=3600, description="seconds between retry passes")

    @field_validator("queries")
    @classmethod
    def _clean_queries(cls, v: list[str]) -> list[str]:
        seen: set[str] = set()
        out: list[str] = []
        for raw in v:
            q = (raw or "").strip()
            if not q or q.lower() in seen:
                continue
            if len(q) > 200:
                raise ValueError("each query must be 200 characters or fewer")
            seen.add(q.lower())
            out.append(q)
        if not out:
            raise ValueError("provide at least one query")
        if len(out) > MAX_BATCH_QUERIES:
            raise ValueError(f"batch mode supports up to {MAX_BATCH_QUERIES} queries at once")
        return out

    @field_validator("proxies")
    @classmethod
    def _clean_proxies(cls, v: list[str]) -> list[str]:
        out: list[str] = []
        for raw in v:
            p = (raw or "").strip()
            if not p:
                continue
            try:
                parse_proxy_string(p)  # validate format; raises ValueError if bad
            except ValueError as e:
                raise ValueError(f"invalid proxy '{p}': {e}")
            out.append(p)
        return out

    @field_validator("center")
    @classmethod
    def _validate_center(cls, v: Optional[str]) -> Optional[str]:
        return _normalise_center(v)

    @model_validator(mode="after")
    def _needs_a_proxy(self) -> "BatchScrapeRequest":
        if not self.proxies:
            raise ValueError(
                "batch mode needs at least one proxy — running parallel Maps "
                "searches from a single bare IP gets blocked almost immediately"
            )
        return self


class ScrapeAccepted(BaseModel):
    """Response for a freshly created job."""

    job_id: str
    status: str
