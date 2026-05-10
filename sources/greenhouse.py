"""Greenhouse public job board API.

Endpoint: https://boards-api.greenhouse.io/v1/boards/<token>/jobs?content=true
No auth required. Stable, recommended primary source.
"""

from __future__ import annotations
import hashlib
import logging
from typing import Iterable
import httpx
from agent.models import Job, JobSource

log = logging.getLogger(__name__)
BASE = "https://boards-api.greenhouse.io/v1/boards/{token}/jobs"


def _make_id(url: str) -> str:
    return "gh_" + hashlib.sha1(url.encode()).hexdigest()[:16]


def fetch(company_tokens: Iterable[str]) -> list[Job]:
    jobs: list[Job] = []
    with httpx.Client(timeout=20.0) as client:
        for token in company_tokens:
            try:
                r = client.get(BASE.format(token=token), params={"content": "true"})
                r.raise_for_status()
                data = r.json()
            except Exception as e:
                log.warning("Greenhouse fetch failed for %s: %s", token, e)
                continue

            for j in data.get("jobs", []):
                url = j.get("absolute_url", "")
                if not url:
                    continue
                location = (j.get("location") or {}).get("name", "")
                content = j.get("content", "") or ""
                # Greenhouse returns HTML-encoded content; orchestrator strips it later
                jobs.append(Job(
                    id=_make_id(url),
                    source=JobSource.GREENHOUSE,
                    company=token.replace("-", " ").title(),
                    title=j.get("title", ""),
                    location=location,
                    remote="remote" in location.lower(),
                    url=url,
                    apply_url=url,
                    description=content,
                    raw=j,
                ))
    log.info("Greenhouse: fetched %d jobs", len(jobs))
    return jobs
