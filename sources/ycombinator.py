"""Y Combinator Work at a Startup public job feed.

WaaS does not expose a public REST API, but the Algolia search index
that powers the job board is reachable. We use the unauth endpoint that
ycombinator.com uses on its public listing pages.

If this breaks (it does occasionally), set sources.ycombinator.enabled: false
in config.yaml and surface a warning.
"""

from __future__ import annotations
import hashlib
import logging
import httpx
from agent.models import Job, JobSource

log = logging.getLogger(__name__)
ALGOLIA_URL = "https://45BWZZJ.algolianet.com/1/indexes/JobProfiles/query"
# Public read-only Algolia keys exposed by the YC frontend (rotated periodically).
ALGOLIA_APP_ID = "45BWZZJ"
ALGOLIA_API_KEY = "Nzc3MjkxYjI0NDQ4MmZiMjFmYzhhNzgwNTRkN2E5NWY0OWExZjAyZWI1ZGYyZDQyZTk2ZDk0OTc1OTc4OWE0YWZpbHRlcnM9JTIycHVibGlzaGVkJTIyJTNBdHJ1ZQ%3D%3D"


def _make_id(url: str) -> str:
    return "yc_" + hashlib.sha1(url.encode()).hexdigest()[:16]


def fetch(query: str = "", hits_per_page: int = 100) -> list[Job]:
    """Fetch published WaaS jobs. NOTE: Algolia keys can change; check console
    network tab on workatastartup.com if this 401s."""
    jobs: list[Job] = []
    headers = {
        "x-algolia-application-id": ALGOLIA_APP_ID,
        "x-algolia-api-key": ALGOLIA_API_KEY,
        "content-type": "application/json",
    }
    body = {"query": query, "hitsPerPage": hits_per_page}
    try:
        with httpx.Client(timeout=20.0) as client:
            r = client.post(ALGOLIA_URL, json=body, headers=headers)
            r.raise_for_status()
            data = r.json()
    except Exception as e:
        log.warning("YC WaaS fetch failed: %s -- check Algolia keys", e)
        return jobs

    for h in data.get("hits", []):
        slug = h.get("slug") or h.get("objectID", "")
        url = f"https://www.workatastartup.com/jobs/{slug}"
        company = (h.get("company") or {}).get("name") if isinstance(h.get("company"), dict) else h.get("company_name", "")
        jobs.append(Job(
            id=_make_id(url),
            source=JobSource.YC,
            company=company or "YC company",
            title=h.get("title", ""),
            location=h.get("location", "") or "",
            remote=bool(h.get("remote")),
            url=url,
            apply_url=url,
            description=h.get("description", "") or "",
            raw=h,
        ))
    log.info("YC WaaS: fetched %d jobs", len(jobs))
    return jobs
