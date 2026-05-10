"""The main agent loop that ties everything together."""

from __future__ import annotations
import logging
import random
import time
from datetime import datetime
from pathlib import Path
import yaml
from agent.models import (Application, ApplicationStatus, FitScore, Job, JobSource,
                          TailoredApplication)
from sources import greenhouse, lever, ashby, ycombinator, custom_pages, indeed, linkedin
from tailor import resume_loader, fit_scorer, resume_tailor, cover_letter
from apply import browser as browser_apply
from enrichment import apollo
from storage import db, sheets

log = logging.getLogger(__name__)


def load_config(path: str = "config.yaml") -> dict:
    with open(path) as f:
        return yaml.safe_load(f)


def discover_jobs(cfg: dict) -> list[Job]:
    out: list[Job] = []
    s = cfg.get("sources", {})

    if s.get("greenhouse", {}).get("enabled"):
        out += greenhouse.fetch(s["greenhouse"].get("company_tokens", []))
    if s.get("lever", {}).get("enabled"):
        out += lever.fetch(s["lever"].get("company_slugs", []))
    if s.get("ashby", {}).get("enabled"):
        out += ashby.fetch(s["ashby"].get("company_slugs", []))
    if s.get("ycombinator", {}).get("enabled"):
        out += ycombinator.fetch()
    if s.get("custom_pages", {}).get("enabled"):
        out += custom_pages.fetch(s["custom_pages"].get("urls", []))
    if s.get("indeed", {}).get("enabled"):
        out += indeed.fetch(s["indeed"].get("queries", []), s["indeed"].get("location", ""))
    if s.get("linkedin", {}).get("enabled"):
        out += linkedin.fetch(s["linkedin"].get("queries", []), s["linkedin"].get("location", "United States"))

    seen, deduped = set(), []
    for j in out:
        if j.id in seen:
            continue
        seen.add(j.id)
        deduped.append(j)
    log.info("Discovered %d unique jobs across all sources", len(deduped))
    return deduped


NON_US_LOCATION_HINTS = [
    # Canada
    "toronto", "vancouver", "montreal", "ottawa", "calgary", "edmonton",
    "winnipeg", "quebec", "halifax", "canada",
    # UK / Ireland
    "london", "manchester", "edinburgh", "glasgow", "bristol", "leeds",
    "birmingham", "cambridge", "oxford", "uk", "u.k.", "united kingdom",
    "england", "scotland", "wales", "northern ireland",
    "ireland", "dublin", "cork",
    # Western Europe
    "berlin", "munich", "frankfurt", "hamburg", "germany",
    "paris", "lyon", "marseille", "france",
    "amsterdam", "rotterdam", "utrecht", "netherlands", "the hague",
    "brussels", "antwerp", "belgium",
    "luxembourg", "zurich", "geneva", "switzerland",
    "vienna", "austria",
    "madrid", "barcelona", "spain",
    "lisbon", "porto", "portugal",
    "rome", "milan", "italy",
    "athens", "greece",
    # Nordics
    "stockholm", "sweden", "copenhagen", "denmark", "oslo", "norway",
    "helsinki", "finland", "reykjavik", "iceland",
    # Eastern Europe / Balkans (this is where Databricks Serbia slipped through)
    "warsaw", "krakow", "poland",
    "prague", "czech", "czech republic", "czechia",
    "budapest", "hungary",
    "bucharest", "romania",
    "sofia", "bulgaria",
    "belgrade", "novi sad", "serbia",
    "zagreb", "croatia",
    "ljubljana", "slovenia",
    "bratislava", "slovakia",
    "tallinn", "estonia", "riga", "latvia", "vilnius", "lithuania",
    # Asia
    "tokyo", "osaka", "japan",
    "seoul", "south korea", "korea",
    "singapore",
    "hong kong", "shanghai", "beijing", "shenzhen", "china",
    "taiwan", "taipei",
    "bangalore", "bengaluru", "hyderabad", "mumbai", "delhi", "pune",
    "chennai", "kolkata", "noida", "gurugram", "gurgaon", "india",
    "manila", "philippines", "jakarta", "indonesia",
    "kuala lumpur", "malaysia", "bangkok", "thailand", "vietnam", "ho chi minh",
    # Oceania
    "sydney", "melbourne", "brisbane", "perth", "australia",
    "auckland", "wellington", "new zealand",
    # Middle East
    "tel aviv", "israel", "jerusalem",
    "dubai", "abu dhabi", "uae", "u.a.e.",
    "riyadh", "saudi arabia",
    # Latin America
    "mexico city", "guadalajara", "mexico",
    "sao paulo", "rio de janeiro", "brasilia", "brazil", "brasil",
    "buenos aires", "argentina",
    "santiago", "chile",
    "bogota", "colombia",
    "lima", "peru",
    # Africa
    "johannesburg", "cape town", "south africa",
    "lagos", "nigeria", "nairobi", "kenya", "cairo", "egypt",
    # Region tags
    "emea", "apac", "latam", "amer (excl us)", "non-us",
]


def passes_filters(job: Job, cfg: dict) -> tuple[bool, str]:
    """Cheap, no-LLM filter. Should drop ~90% of jobs before we spend any money."""
    f = cfg.get("filters", {})
    title_low = job.title.lower()
    desc_low = job.description.lower()
    loc_low = (job.location or "").lower()

    if f.get("remote_only") and not job.remote:
        return False, "remote_only filter"

    countries = [c.lower() for c in f.get("countries", [])]
    is_us_only = countries and all(
        c in {"united states", "us", "usa", "remote"} for c in countries
    )
    if is_us_only and loc_low:
        if any(hint in loc_low for hint in NON_US_LOCATION_HINTS):
            return False, f"non-US location: {job.location}"
    excludes = [t.lower() for t in cfg.get("profile", {}).get("exclude_titles", [])]
    if any(e in title_low for e in excludes):
        return False, "title excluded"
    desired = [t.lower() for t in cfg.get("profile", {}).get("desired_titles", [])]
    if desired and not any(d in title_low for d in desired):
        return False, "title not in desired list"
    if job.company.lower() in [c.lower() for c in f.get("exclude_companies", [])]:
        return False, "company excluded"
    must_kw = [k.lower() for k in f.get("must_include_keywords", [])]
    if must_kw and not any(k in desc_low for k in must_kw):
        return False, "missing required keyword"
    bad_kw = [k.lower() for k in f.get("exclude_keywords", [])]
    if any(k in desc_low for k in bad_kw):
        return False, "disqualifying keyword present"

    import re
    your_yoe = cfg.get("profile", {}).get("years_experience", 0)
    max_yoe_required = f.get("max_yoe_required", 0)
    if max_yoe_required:
        yoe_matches = re.findall(r"(\d+)\+?\s*(?:years?|yrs?)", desc_low)
        relevant = [int(y) for y in yoe_matches if 1 <= int(y) <= 15]
        if relevant:
            highest = max(relevant)
            if highest > max_yoe_required:
                return False, f"requires {highest}+ yoe (you have {your_yoe})"
    return True, ""


def _load_pending_jobs(c) -> list[tuple[Job, FitScore | None]]:
    """Jobs stuck mid-pipeline (status='scored' or 'failed') that should be
    advanced to tailoring. Returns list of (Job, existing FitScore-or-None)."""
    rows = c.execute("""
        SELECT j.id, j.source, j.company, j.title, j.location, j.url, j.apply_url,
               j.description, a.fit_score
        FROM applications a JOIN jobs j ON j.id = a.job_id
        WHERE a.status IN ('scored', 'failed')
    """).fetchall()
    out: list[tuple[Job, FitScore | None]] = []
    for r in rows:
        try:
            job = Job(
                id=r["id"],
                source=JobSource(r["source"]),
                company=r["company"],
                title=r["title"],
                location=r["location"] or "",
                url=r["url"],
                apply_url=r["apply_url"],
                description=r["description"] or "",
            )
        except Exception as e:
            log.warning("Could not reconstruct pending job %s: %s", r["id"], e)
            continue
        fit = (FitScore(score=r["fit_score"], reasoning="(resumed)")
               if r["fit_score"] is not None else None)
        out.append((job, fit))
    return out


def _advance_job(c, job: Job, fit: FitScore, cfg: dict, profile: dict,
                 resume_text: str, out_dir: Path, apps_cfg: dict) -> str | None:
    """Tailor + apply for a job that has already been scored. Returns final status name."""
    try:
        resume_path = resume_tailor.tailor(resume_text, profile, job, out_dir)
        cover_path = cover_letter.write(resume_text, profile, job, out_dir)
    except Exception as e:
        db.set_status(c, Application(job=job, status=ApplicationStatus.FAILED, fit=fit, error=str(e)))
        return None

    tailored = TailoredApplication(
        job_id=job.id, resume_path=str(resume_path), cover_letter_path=str(cover_path),
    )
    db.set_status(c, Application(job=job, status=ApplicationStatus.TAILORED, fit=fit, tailored=tailored))

    try:
        result = browser_apply.submit_application(
            job, tailored, profile,
            resume_text=resume_text,
            headless=apps_cfg.get("headless", True),
            dry_run=apps_cfg.get("dry_run", True),
            require_approval=apps_cfg.get("require_human_approval", True),
        )
    except Exception as e:
        db.set_status(c, Application(job=job, status=ApplicationStatus.FAILED, fit=fit,
                                     tailored=tailored, error=str(e)))
        return None

    if result.submitted:
        final_status = ApplicationStatus.SUBMITTED
        db.set_status(c, Application(
            job=job, status=final_status, fit=fit,
            tailored=tailored, submitted_at=datetime.utcnow(),
        ))
    elif result.needs_human:
        final_status = ApplicationStatus.NEEDS_HUMAN
        db.set_status(c, Application(
            job=job, status=final_status, fit=fit,
            tailored=tailored, error="; ".join(result.needs_human),
        ))
    else:
        final_status = ApplicationStatus.READY
        db.set_status(c, Application(
            job=job, status=final_status, fit=fit, tailored=tailored,
            error=result.notes,
        ))

    sheets.append_application(job.company, final_status.value)
    return final_status.value


def run(cfg_path: str = "config.yaml") -> None:
    cfg = load_config(cfg_path)
    profile = cfg["profile"]
    apps_cfg = cfg.get("applications", {})
    enrich_cfg = cfg.get("enrichment", {})

    resume_text = resume_loader.load_resume(profile["resume_path"])
    log.info("Loaded master resume (%d chars)", len(resume_text))

    sheets.ensure_template()

    jobs = discover_jobs(cfg)
    out_dir = Path("data/tailored")

    submitted_this_run = 0
    apps_per_run = apps_cfg.get("max_per_run", 25)
    min_fit = cfg["filters"].get("min_fit_score", 0.6)

    with db.conn() as c:
        # 1) Resume any jobs stuck at 'scored' or 'failed'
        pending = _load_pending_jobs(c)
        if pending:
            log.info("Resuming %d pending jobs", len(pending))
        for job, existing_fit in pending:
            if submitted_this_run >= apps_per_run:
                log.info("Hit max_per_run cap (%d) during resume", apps_per_run)
                break
            fit = existing_fit or FitScore(score=min_fit, reasoning="(resumed without score)")
            if fit.score < min_fit:
                continue
            status = _advance_job(c, job, fit, cfg, profile, resume_text, out_dir, apps_cfg)
            if status == ApplicationStatus.SUBMITTED.value:
                submitted_this_run += 1
            lo, hi = apps_cfg.get("randomize_delay_seconds", [3, 10])
            time.sleep(random.uniform(lo, hi))

        # 2) Process newly-discovered jobs
        for job in jobs:
            if submitted_this_run >= apps_per_run:
                log.info("Hit max_per_run cap (%d)", apps_per_run)
                break

            inserted = db.upsert_job(c, job)
            if not inserted:
                log.debug("Already seen %s @ %s, skipping", job.title, job.company)
                continue

            ok, reason = passes_filters(job, cfg)
            if not ok:
                db.set_status(c, Application(job=job, status=ApplicationStatus.SKIPPED, error=reason))
                continue

            try:
                fit = fit_scorer.score(resume_text, profile, job)
            except Exception as e:
                log.warning("Fit scoring failed for %s/%s: %s", job.company, job.title, e)
                continue

            db.set_status(c, Application(job=job, status=ApplicationStatus.SCORED, fit=fit))
            if fit.score < min_fit:
                db.set_status(c, Application(job=job, status=ApplicationStatus.SKIPPED, fit=fit,
                                             error=f"fit {fit.score:.2f} below threshold"))
                continue

            status = _advance_job(c, job, fit, cfg, profile, resume_text, out_dir, apps_cfg)
            if status == ApplicationStatus.SUBMITTED.value:
                submitted_this_run += 1

            lo, hi = apps_cfg.get("randomize_delay_seconds", [3, 10])
            time.sleep(random.uniform(lo, hi))

            if (submitted_this_run > 0 and
                submitted_this_run % enrich_cfg.get("trigger_after_n_applications", 10) == 0):
                run_enrichment(c, cfg)

    with db.conn() as c:
        run_enrichment(c, cfg)


def run_enrichment(c, cfg: dict) -> None:
    if not cfg.get("enrichment", {}).get("enabled", True):
        log.info("Enrichment disabled in config; skipping")
        return
    pending = db.submitted_jobs_pending_enrichment(c)
    if not pending:
        log.info("No companies pending enrichment")
        return
    titles = cfg["enrichment"]["roles_to_find"]
    new_contacts = []
    seen_companies = set()
    for row in pending:
        company = row["company"]
        if company in seen_companies:
            continue
        seen_companies.add(company)
        domain = apollo.domain_for(company)
        try:
            ks = apollo.find_contacts(
                company=company, company_domain=domain, titles=titles,
                associated_job_id=row["id"],
                reveal_emails=cfg["enrichment"].get("verify_emails", True),
            )
        except Exception as e:
            log.warning("Apollo enrichment failed for %s: %s", company, e)
            continue
        new_contacts += ks
    if not new_contacts:
        return
    db.insert_contacts(c, new_contacts)
    try:
        sheets.append_contacts(new_contacts, tab=cfg["enrichment"].get("google_sheet_tab", "Contacts"))
    except Exception as e:
        log.warning("Sheets sync failed: %s -- contacts still saved to local DB", e)