"""Ashby public job board API.

Endpoint: https://api.ashbyhq.com/posting-api/job-board/<slug>?includeCompensation=true
No auth required for public boards.
"""

from __future__ import annotations
import hashlib
import logging
from typing import Iterable
import httpx
from agent.models import Job, JobSource

log = logging.getLogger(__name__)
BASE = "https://api.ashbyhq.com/posting-api/job-board/{slug}"


def _make_id(url: str) -> str:
    return "ab_" + hashlib.sha1(url.encode()).hexdigest()[:16]


def fetch(company_slugs: Iterable[str]) -> list[Job]:
    jobs: list[Job] = []
    with httpx.Client(timeout=20.0) as client:
        for slug in company_slugs:
            try:
                r = client.get(BASE.format(slug=slug), params={"includeCompensation": "true"})
                r.raise_for_status()
                data = r.json()
            except Exception as e:
                log.warning("Ashby fetch failed for %s: %s", slug, e)
                continue

            for j in data.get("jobs", []):
                url = j.get("jobUrl", "") or j.get("applyUrl", "")
                if not url:
                    continue
                location = j.get("locationName", "") or ""
                jobs.append(Job(
                    id=_make_id(url),
                    source=JobSource.ASHBY,
                    company=slug.replace("-", " ").title(),
                    title=j.get("title", ""),
                    location=location,
                    remote=bool(j.get("isRemote")),
                    url=url,
                    apply_url=j.get("applyUrl") or url,
                    description=j.get("descriptionPlain") or j.get("descriptionHtml", ""),
                    raw=j,
                ))
    log.info("Ashby: fetched %d jobs", len(jobs))
    return jobs
