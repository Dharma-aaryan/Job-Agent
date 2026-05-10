"""Indeed listings.

WARNING: Indeed actively blocks automated traffic and their ToS prohibits scraping.
For production use, prefer:
- Official Indeed Publisher API (deprecated for new accounts)
- Adzuna or SerpAPI as proxies (paid, but ToS-compliant)
- Manual export of saved searches

This module uses Indeed's public RSS feed which is the lowest-risk path that
still produces structured results. It returns sparse data; you usually want
to combine it with Greenhouse/Lever/Ashby for the actual JD content.
"""

from __future__ import annotations
import hashlib
import logging
from typing import Iterable
import feedparser
from agent.models import Job, JobSource

log = logging.getLogger(__name__)
RSS = "https://www.indeed.com/rss"


def _make_id(url: str) -> str:
    return "in_" + hashlib.sha1(url.encode()).hexdigest()[:16]


def fetch(queries: Iterable[str], location: str = "") -> list[Job]:
    jobs: list[Job] = []
    for q in queries:
        url = f"{RSS}?q={q.replace(' ', '+')}&l={location.replace(' ', '+')}"
        try:
            feed = feedparser.parse(url)
        except Exception as e:
            log.warning("Indeed RSS failed for %r: %s", q, e)
            continue
        for entry in feed.entries:
            link = entry.get("link", "")
            if not link:
                continue
            title = entry.get("title", "")
            # Indeed RSS titles look like "Software Engineer - Acme Inc - New York, NY"
            parts = [p.strip() for p in title.split(" - ")]
            company = parts[1] if len(parts) > 1 else ""
            location_str = parts[2] if len(parts) > 2 else location
            jobs.append(Job(
                id=_make_id(link),
                source=JobSource.INDEED,
                company=company,
                title=parts[0],
                location=location_str,
                url=link,
                apply_url=link,
                description=entry.get("summary", ""),
                raw=dict(entry),
            ))
    log.info("Indeed: fetched %d jobs", len(jobs))
    return jobs
