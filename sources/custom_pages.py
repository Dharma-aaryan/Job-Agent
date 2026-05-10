"""Generic career-page scraper for companies that don't use Greenhouse/Lever/Ashby.

Strategy:
1. Fetch the URL.
2. Use heuristics + an LLM pass to extract a list of {title, location, url}.
3. The orchestrator handles dedup and detail fetching.

For consistently-changing careers pages, prefer setting up an RSS or sitemap
feed if one exists; this is the fallback when none does.
"""

from __future__ import annotations
import hashlib
import json
import logging
from typing import Iterable
import httpx
from bs4 import BeautifulSoup
from agent.models import Job, JobSource
from agent.llm import chat

log = logging.getLogger(__name__)

EXTRACTOR_SYSTEM = """You extract job postings from a careers page. Output STRICT JSON:
{"jobs": [{"title": "...", "location": "...", "url": "absolute or relative url"}]}
Skip non-job links (login, privacy, blog, etc). If no jobs found, output {"jobs": []}.
No prose outside the JSON."""


def _make_id(url: str) -> str:
    return "cp_" + hashlib.sha1(url.encode()).hexdigest()[:16]


def _absolute(base: str, href: str) -> str:
    if href.startswith("http"):
        return href
    if href.startswith("/"):
        from urllib.parse import urlparse
        p = urlparse(base)
        return f"{p.scheme}://{p.netloc}{href}"
    return base.rstrip("/") + "/" + href


def fetch(urls: Iterable[str]) -> list[Job]:
    jobs: list[Job] = []
    headers = {"User-Agent": "Mozilla/5.0 (compatible; JobAgent/1.0)"}
    with httpx.Client(timeout=25.0, headers=headers, follow_redirects=True) as client:
        for url in urls:
            try:
                r = client.get(url)
                r.raise_for_status()
                soup = BeautifulSoup(r.text, "lxml")
                # Cap text we send to the LLM
                text = soup.get_text("\n", strip=True)[:12000]
                links = [
                    {"text": a.get_text(strip=True), "href": a.get("href", "")}
                    for a in soup.find_all("a")
                    if a.get("href")
                ][:200]
                user_msg = json.dumps({"page_url": url, "page_text": text, "links": links})
                raw = chat(EXTRACTOR_SYSTEM, user_msg, max_tokens=2000)
                data = json.loads(raw)
            except Exception as e:
                log.warning("Custom page fetch failed for %s: %s", url, e)
                continue

            from urllib.parse import urlparse
            company = urlparse(url).netloc.replace("www.", "").split(".")[0].title()
            for j in data.get("jobs", []):
                full_url = _absolute(url, j.get("url", ""))
                if not full_url:
                    continue
                jobs.append(Job(
                    id=_make_id(full_url),
                    source=JobSource.CUSTOM,
                    company=company,
                    title=j.get("title", ""),
                    location=j.get("location", ""),
                    url=full_url,
                    apply_url=full_url,
                    description="",  # filled in later by detail fetcher
                    raw=j,
                ))
    log.info("Custom pages: fetched %d jobs", len(jobs))
    return jobs
