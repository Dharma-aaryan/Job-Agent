"""Lever public postings API.

Endpoint: https://api.lever.co/v0/postings/<company>?mode=json
No auth required.
"""

from __future__ import annotations
import hashlib
import logging
from typing import Iterable
import httpx
from agent.models import Job, JobSource

log = logging.getLogger(__name__)
BASE = "https://api.lever.co/v0/postings/{slug}"


def _make_id(url: str) -> str:
    return "lv_" + hashlib.sha1(url.encode()).hexdigest()[:16]


def fetch(company_slugs: Iterable[str]) -> list[Job]:
    jobs: list[Job] = []
    with httpx.Client(timeout=20.0) as client:
        for slug in company_slugs:
            try:
                r = client.get(BASE.format(slug=slug), params={"mode": "json"})
                r.raise_for_status()
                data = r.json()
            except Exception as e:
                log.warning("Lever fetch failed for %s: %s", slug, e)
                continue

            for j in data:
                url = j.get("hostedUrl", "")
                if not url:
                    continue
                cats = j.get("categories", {}) or {}
                location = cats.get("location", "")
                desc = j.get("descriptionPlain") or j.get("description", "")
                jobs.append(Job(
                    id=_make_id(url),
                    source=JobSource.LEVER,
                    company=slug.replace("-", " ").title(),
                    title=j.get("text", ""),
                    location=location,
                    remote="remote" in str(location).lower(),
                    url=url,
                    apply_url=j.get("applyUrl") or url,
                    description=desc,
                    raw=j,
                ))
    log.info("Lever: fetched %d jobs", len(jobs))
    return jobs
