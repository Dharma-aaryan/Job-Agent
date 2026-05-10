"""Apollo.io contact enrichment.

Docs: https://apolloapi.com/docs/

We use two endpoints:
1. /v1/mixed_people/search  -- find people at a company by title
2. /v1/people/match         -- enrich a single person with verified email

Apollo charges credits per email reveal, so we batch and dedupe carefully.
"""

from __future__ import annotations
import logging
import os
from typing import Iterable
import httpx
from tenacity import retry, stop_after_attempt, wait_exponential
from agent.models import Contact

log = logging.getLogger(__name__)
BASE = "https://api.apollo.io/v1"


def _headers() -> dict:
    key = os.getenv("APOLLO_API_KEY")
    if not key:
        raise RuntimeError("APOLLO_API_KEY not set in environment")
    return {
        "Cache-Control": "no-cache",
        "Content-Type": "application/json",
        "X-Api-Key": key,
    }


@retry(stop=stop_after_attempt(3), wait=wait_exponential(min=2, max=20))
def _search(company_domain: str, titles: list[str], page: int = 1, per_page: int = 10) -> dict:
    body = {
        "q_organization_domains": company_domain,
        "person_titles": titles,
        "page": page,
        "per_page": per_page,
    }
    with httpx.Client(timeout=25.0) as client:
        r = client.post(f"{BASE}/mixed_people/search", headers=_headers(), json=body)
        r.raise_for_status()
        return r.json()


@retry(stop=stop_after_attempt(3), wait=wait_exponential(min=2, max=20))
def _match(person_id: str) -> dict:
    """Reveal the verified email on a person record. Costs credits."""
    body = {"id": person_id, "reveal_personal_emails": False}
    with httpx.Client(timeout=25.0) as client:
        r = client.post(f"{BASE}/people/match", headers=_headers(), json=body)
        r.raise_for_status()
        return r.json()


def find_contacts(
    company: str,
    company_domain: str,
    titles: Iterable[str],
    *,
    associated_job_id: str | None = None,
    max_per_company: int = 5,
    reveal_emails: bool = True,
) -> list[Contact]:
    """Find up to N relevant contacts at a company. Returns Contact records."""
    contacts: list[Contact] = []
    titles = list(titles)
    try:
        result = _search(company_domain, titles, per_page=max_per_company)
    except Exception as e:
        log.warning("Apollo search failed for %s: %s", company, e)
        return contacts

    for person in result.get("people", [])[:max_per_company]:
        email = person.get("email")
        verified = False
        if reveal_emails and not email:
            try:
                detail = _match(person["id"])
                p = detail.get("person") or {}
                email = p.get("email")
                verified = (p.get("email_status") == "verified")
            except Exception as e:
                log.warning("Apollo match failed for %s: %s", person.get("name"), e)

        contacts.append(Contact(
            company=company,
            company_domain=company_domain,
            name=person.get("name", ""),
            title=person.get("title", ""),
            email=email,
            email_verified=verified,
            linkedin_url=person.get("linkedin_url"),
            associated_job_id=associated_job_id,
        ))
    log.info("Apollo: %d contacts for %s", len(contacts), company)
    return contacts


def domain_for(company_name: str) -> str:
    """Best-effort guess for a company's primary domain. Override with manual mapping
    if you have known domains, since Apollo's organization search costs credits too."""
    # Simple heuristic; production users should maintain a mapping table.
    cleaned = "".join(c.lower() for c in company_name if c.isalnum())
    return f"{cleaned}.com"
