"""LinkedIn Jobs (public listings only).

IMPORTANT LEGAL/TOS NOTE:
- Scraping authenticated LinkedIn pages violates their ToS and has gotten
  many accounts permanently banned. Do not log in with this module.
- Public LinkedIn job pages (no login required) are a grey area; hiQ v.
  LinkedIn went LinkedIn's way on the broader question. Use sparingly.
- For volume, use the official LinkedIn Talent / Jobs API (requires
  partner status), or a third-party reseller (Adzuna, SerpAPI's LinkedIn
  Jobs endpoint, or Bright Data's compliant LinkedIn dataset).

This module hits the public guest-API job search that powers the
unauthenticated jobs page. It is best-effort and may break.
"""

from __future__ import annotations
import hashlib
import logging
from typing import Iterable
import httpx
from bs4 import BeautifulSoup
from agent.models import Job, JobSource

log = logging.getLogger(__name__)
SEARCH = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"


def _make_id(url: str) -> str:
    return "li_" + hashlib.sha1(url.encode()).hexdigest()[:16]


def fetch(queries: Iterable[str], location: str = "United States") -> list[Job]:
    jobs: list[Job] = []
    headers = {"User-Agent": "Mozilla/5.0"}
    with httpx.Client(timeout=20.0, headers=headers) as client:
        for q in queries:
            try:
                r = client.get(SEARCH, params={"keywords": q, "location": location, "start": 0})
                r.raise_for_status()
                soup = BeautifulSoup(r.text, "lxml")
            except Exception as e:
                log.warning("LinkedIn fetch failed for %r: %s -- consider disabling this source", q, e)
                continue

            for li in soup.find_all("li"):
                a = li.find("a", class_="base-card__full-link") or li.find("a")
                if not a or not a.get("href"):
                    continue
                title_el = li.find("h3")
                company_el = li.find("h4")
                loc_el = li.find("span", class_="job-search-card__location")
                link = a["href"].split("?")[0]
                jobs.append(Job(
                    id=_make_id(link),
                    source=JobSource.LINKEDIN,
                    company=(company_el.get_text(strip=True) if company_el else ""),
                    title=(title_el.get_text(strip=True) if title_el else ""),
                    location=(loc_el.get_text(strip=True) if loc_el else location),
                    url=link,
                    apply_url=link,
                    description="",
                    raw={},
                ))
    log.info("LinkedIn: fetched %d jobs", len(jobs))
    return jobs
