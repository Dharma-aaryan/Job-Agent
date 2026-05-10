"""CLI entry point.

Examples:
    python main.py run                # Discover, score, tailor, apply (dry-run by default)
    python main.py discover           # Just fetch jobs and write to DB
    python main.py enrich             # Just run Apollo for already-applied jobs
    python main.py status             # Show counts
"""

from __future__ import annotations
import logging
import os
import sys
from pathlib import Path
import typer
from dotenv import load_dotenv
from rich.console import Console
from rich.table import Table

sys.path.insert(0, str(Path(__file__).parent))

load_dotenv()
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
)

app = typer.Typer(help="Agentic job-application + Apollo enrichment bot")
console = Console()


@app.command()
def run(config: str = "config.yaml"):
    """Full pipeline: discover -> score -> tailor -> apply -> enrich."""
    from agent.orchestrator import run as run_loop
    run_loop(config)


@app.command()
def discover(config: str = "config.yaml"):
    """Fetch jobs from all sources and persist to the local DB only."""
    from agent.orchestrator import discover_jobs, load_config
    from storage import db
    cfg = load_config(config)
    jobs = discover_jobs(cfg)
    n_new = 0
    with db.conn() as c:
        for j in jobs:
            if db.upsert_job(c, j):
                n_new += 1
    console.print(f"[green]Discovered {len(jobs)} jobs ({n_new} new)[/green]")


@app.command()
def enrich(config: str = "config.yaml"):
    """Run Apollo for any already-submitted jobs that lack contacts."""
    from agent.orchestrator import load_config, run_enrichment
    from storage import db
    cfg = load_config(config)
    with db.conn() as c:
        run_enrichment(c, cfg)


@app.command()
def status():
    """Print a summary of the local DB."""
    from storage import db
    with db.conn() as c:
        rows = c.execute(
            "SELECT status, COUNT(*) AS n FROM applications GROUP BY status"
        ).fetchall()
        contacts = c.execute("SELECT COUNT(*) FROM contacts").fetchone()[0]
        jobs = c.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
    t = Table(title="Job Agent Status")
    t.add_column("Bucket")
    t.add_column("Count", justify="right")
    t.add_row("Jobs in DB", str(jobs))
    for r in rows:
        t.add_row(f"App: {r['status']}", str(r["n"]))
    t.add_row("Contacts", str(contacts))
    console.print(t)


@app.command("submit-ready")
def submit_ready(config: str = "config.yaml", auto: bool = False):
    """Submit jobs in 'ready' state (already tailored, awaiting submit).

    Auto-converts any leftover .md tailored docs to PDF before upload.
    Auto-skips jobs whose location is non-US when filters.countries is US-only.
    Pass --auto to skip the per-job y/N prompt.
    """
    from datetime import datetime
    from agent.orchestrator import load_config, NON_US_LOCATION_HINTS
    from agent.models import (Application, ApplicationStatus, FitScore, Job,
                              JobSource, TailoredApplication)
    from apply import browser as browser_apply
    from storage import db, sheets
    from tailor.pdf_converter import md_to_pdf

    cfg = load_config(config)
    profile = cfg["profile"]
    apps_cfg = cfg.get("applications", {})
    f = cfg.get("filters", {})
    countries = [c.lower() for c in f.get("countries", [])]
    is_us_only = countries and all(
        c in {"united states", "us", "usa", "remote"} for c in countries
    )

    with db.conn() as c:
        rows = c.execute(
            """SELECT j.id, j.source, j.company, j.title, j.location, j.url,
                      j.apply_url, j.description, a.fit_score,
                      a.resume_path, a.cover_letter_path
               FROM applications a JOIN jobs j ON j.id = a.job_id
               WHERE a.status = 'ready'"""
        ).fetchall()
        if not rows:
            console.print("[yellow]No jobs in 'ready' state[/yellow]")
            return

        console.print(f"[green]Found {len(rows)} ready job(s) to submit[/green]\n")

        for r in rows:
            job = Job(
                id=r["id"], source=JobSource(r["source"]), company=r["company"],
                title=r["title"], location=r["location"] or "",
                url=r["url"], apply_url=r["apply_url"],
                description=r["description"] or "",
            )
            fit = FitScore(score=r["fit_score"] or 0.5, reasoning="(submit-ready)")

            # Auto-skip non-US jobs that slipped past the original filter
            loc_low = (job.location or "").lower()
            if is_us_only and loc_low and any(h in loc_low for h in NON_US_LOCATION_HINTS):
                console.print(f"\n[yellow]Skipping non-US: {job.title} @ {job.company} ({job.location})[/yellow]")
                db.set_status(c, Application(
                    job=job, status=ApplicationStatus.SKIPPED, fit=fit,
                    error=f"non-US location: {job.location}",
                ))
                continue

            # Auto-skip jobs whose title now matches an exclude term
            # (catches manager/senior/etc that slipped past the original filter
            # or got dragged in by a too-broad SQL reset)
            title_low = (job.title or "").lower()
            excludes_now = [t.lower() for t in cfg.get("profile", {}).get("exclude_titles", [])]
            hit = next((e for e in excludes_now if e in title_low), None)
            if hit:
                console.print(f"\n[yellow]Skipping (title contains '{hit}'): {job.title} @ {job.company}[/yellow]")
                db.set_status(c, Application(
                    job=job, status=ApplicationStatus.SKIPPED, fit=fit,
                    error=f"title excluded: contains '{hit}'",
                ))
                continue

            # Auto-skip jobs whose title doesn't match desired_titles
            desired_now = [t.lower() for t in cfg.get("profile", {}).get("desired_titles", [])]
            if desired_now and not any(d in title_low for d in desired_now):
                console.print(f"\n[yellow]Skipping (title not in desired list): {job.title} @ {job.company}[/yellow]")
                db.set_status(c, Application(
                    job=job, status=ApplicationStatus.SKIPPED, fit=fit,
                    error="title not in desired list",
                ))
                continue

            resume_path = Path(r["resume_path"]) if r["resume_path"] else None
            cover_path = Path(r["cover_letter_path"]) if r["cover_letter_path"] else None
            if resume_path and resume_path.suffix == ".md":
                pdf = resume_path.with_suffix(".pdf")
                if not pdf.exists():
                    console.print(f"  Converting {resume_path.name} -> PDF")
                    pdf = md_to_pdf(resume_path, kind="resume")
                resume_path = pdf
            if cover_path and cover_path.suffix == ".md":
                pdf = cover_path.with_suffix(".pdf")
                if not pdf.exists():
                    console.print(f"  Converting {cover_path.name} -> PDF")
                    pdf = md_to_pdf(cover_path, kind="cover")
                cover_path = pdf

            tailored = TailoredApplication(
                job_id=job.id,
                resume_path=str(resume_path) if resume_path else "",
                cover_letter_path=str(cover_path) if cover_path else "",
            )

            console.print(f"\n[bold]{job.title} @ {job.company}[/bold]")
            console.print(f"  Apply URL: {job.url}")
            console.print(f"  Resume: {resume_path}")
            console.print(f"  Cover:  {cover_path}")

            if not auto:
                ans = input("  Submit this application? [y/N/q] ").strip().lower()
                if ans == "q":
                    console.print("[yellow]Stopping.[/yellow]")
                    return
                if ans != "y":
                    console.print("  [yellow]Skipped[/yellow]")
                    continue

            try:
                result = browser_apply.submit_application(
                    job, tailored, profile,
                    headless=False,                # always visible in assisted mode
                    dry_run=False,
                    require_approval=False,
                    assisted_mode=True,            # pause for human to finish + submit
                )
            except Exception as e:
                console.print(f"  [red]Error: {e}[/red]")
                db.set_status(c, Application(
                    job=job, status=ApplicationStatus.FAILED, fit=fit,
                    tailored=tailored, error=str(e),
                ))
                continue

            # Assisted mode signals "user pressed q" via a sentinel needs_human entry
            if "__USER_QUIT__" in (result.needs_human or []):
                console.print("[yellow]Stopping submit-ready loop.[/yellow]")
                return

            if result.submitted:
                console.print(f"  [green]Submitted![/green]")
                db.set_status(c, Application(
                    job=job, status=ApplicationStatus.SUBMITTED, fit=fit,
                    tailored=tailored, submitted_at=datetime.utcnow(),
                ))
                try:
                    sheets.append_application(job.company, "submitted")
                except Exception:
                    pass
            elif result.needs_human:
                console.print(f"  [yellow]Needs human: {result.needs_human}[/yellow]")
                db.set_status(c, Application(
                    job=job, status=ApplicationStatus.NEEDS_HUMAN, fit=fit,
                    tailored=tailored, error="; ".join(result.needs_human),
                ))
            else:
                console.print(f"  [yellow]Did not submit: {result.notes}[/yellow]")

@app.command()
def learn(url: str):
    """Open URL in a visible browser, wait for you to fill the form, then capture
    every field's (label, value) pair into data/learned_answers.json. Subsequent
    submit-ready runs will reuse those values automatically.

    Usage:
        python main.py learn "https://www.sofi.com/careers/job/?gh_jid=7581360003"
    """
    import time
    import json as _json
    from urllib.parse import urlparse, parse_qs
    from playwright.sync_api import sync_playwright
    from apply import learned as learned_lib

    CAPTURE_JS = """() => {
        const SKIP = new Set(['hidden','submit','button','reset','image','search','file']);

        // Containers we should NEVER capture from — cookie banners, privacy
        // panels, consent dialogs. Use SPECIFIC vendor IDs/classes only;
        // anything broader (like [id*="cookie"]) catches legitimate form
        // fields that happen to mention "cookie" somewhere.
        function inCookieRegion(el) {
            return !!el.closest(
                // OneTrust
                '#onetrust-banner-sdk, #onetrust-pc-sdk, #onetrust-consent-sdk, ' +
                '.ot-sdk-container, .optanon-alert-box-wrapper, ' +
                // Cookiebot
                '#CybotCookiebotDialog, .CybotCookiebotDialog, ' +
                // TrustArc
                '#truste-consent-track, .truste-banner, .trustarc-banner, ' +
                // Generic vendor patterns
                '#cookie-banner, .cookie-banner, ' +
                '#cookie-consent, .cookie-consent, ' +
                '#cookie-notice, .cookie-notice, ' +
                '[aria-label="Cookie banner"], [aria-label="Cookie Banner"]'
            );
        }

        function getLabel(el) {
            if (el.labels && el.labels[0]) return el.labels[0].innerText.trim();
            if (el.id) {
                const lbl = document.querySelector('label[for="'+el.id+'"]');
                if (lbl) return lbl.innerText.trim();
            }
            const aria = el.getAttribute('aria-label');
            if (aria) return aria;
            const lb = el.getAttribute('aria-labelledby');
            if (lb) {
                const t = document.getElementById(lb);
                if (t) return t.innerText.trim();
            }
            if (el.placeholder) return el.placeholder;
            let p = el.parentElement;
            for (let i=0;i<6&&p;i++,p=p.parentElement) {
                const lbl = p.querySelector('label, legend, [class*="label"], [class*="Label"]');
                if (lbl && !lbl.contains(el)) return lbl.innerText.trim();
            }
            return el.name || '';
        }
        const out = [];
        const radioSeen = new Set();

        document.querySelectorAll('input, textarea, select').forEach(el => {
            const type = (el.type || '').toLowerCase();
            if (SKIP.has(type)) return;
            if (inCookieRegion(el)) return;        // skip cookie/privacy toggles
            let value = '', opts = [];
            if (el.tagName === 'SELECT') {
                const sel = el.options[el.selectedIndex];
                value = sel ? sel.text.trim() : '';
                opts = Array.from(el.options).map(o => o.text.trim()).filter(Boolean);
                if (!value || /^(select|--|please|choose)/i.test(value)) return;
            } else if (type === 'radio' || type === 'checkbox') {
                if (!el.checked) return;
                value = getLabel(el) || el.value || '';
                if (el.name) {
                    if (radioSeen.has(type+':'+el.name)) return;
                    radioSeen.add(type+':'+el.name);
                }
            } else {
                value = (el.value || '').trim();
                if (!value) return;
            }
            const label = getLabel(el);
            if (!label || label.length > 300) return;
            out.push({label, type: el.tagName === 'SELECT' ? 'select' : type,
                      value, options_seen: opts});
        });

        // React-select / combobox values
        document.querySelectorAll('div[class*="-control"], div.select__control').forEach(el => {
            if (inCookieRegion(el)) return;
            const v = el.querySelector('div[class*="singleValue"], div[class*="-singleValue"]');
            if (!v) return;
            const value = v.innerText.trim();
            if (!value) return;
            let label = '';
            let p = el.parentElement;
            for (let i=0;i<6&&p;i++,p=p.parentElement) {
                const lbl = p.querySelector('label, legend');
                if (lbl && !lbl.contains(el)) { label = lbl.innerText.trim(); break; }
            }
            if (label) out.push({label, type: 'combobox', value, options_seen: []});
        });
        return out;
    }"""

    portal_hint = urlparse(url).netloc.replace("www.", "").split(".")[0]

    console.print(f"[bold]Learning mode:[/bold] {url}")
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        ctx = browser.new_context()
        page = ctx.new_page()
        page.goto(url, wait_until="domcontentloaded", timeout=45_000)
        time.sleep(2)

        # Dismiss cookies — prefer Reject, fall back to Accept if needed
        reject_selectors = [
            "#onetrust-reject-all-handler",
            "#CybotCookiebotDialogBodyButtonDecline",
            "#truste-consent-required",
            "button:has-text('Reject All Cookies')",
            "button:has-text('Reject All')",
            "button:has-text('Reject all')",
            "button:has-text('Decline All')",
            "button:has-text('Only Essential')",
            "button:has-text('Necessary Only')",
        ]
        accept_fallback = [
            "#onetrust-accept-btn-handler",
            "#CybotCookiebotDialogBodyButtonAccept",
            "button:has-text('Accept All Cookies')",
            "button:has-text('Accept All')",
        ]
        dismissed = False
        for sel in reject_selectors:
            try:
                btn = page.query_selector(sel)
                if btn and btn.is_visible():
                    btn.click(timeout=5_000)
                    console.print(f"  Rejected cookies via {sel}")
                    time.sleep(2)
                    dismissed = True
                    break
            except Exception:
                continue
        if not dismissed:
            for sel in accept_fallback:
                try:
                    btn = page.query_selector(sel)
                    if btn and btn.is_visible():
                        btn.click(timeout=5_000)
                        console.print(f"  No reject option; accepted cookies via {sel}")
                        time.sleep(2)
                        break
                except Exception:
                    continue

        # If the URL has gh_jid, jump to direct GH form
        try:
            qs = parse_qs(urlparse(url).query)
            gh_jid = (qs.get("gh_jid") or [None])[0]
            if gh_jid:
                token = portal_hint
                direct = f"https://boards.greenhouse.io/{token}/jobs/{gh_jid}"
                console.print(f"  Trying direct Greenhouse URL: {direct}")
                page.goto(direct, wait_until="domcontentloaded", timeout=30_000)
                time.sleep(3)
        except Exception as e:
            console.print(f"  GH redirect failed: {e}")

        console.print()
        console.print("=" * 70)
        console.print("[bold yellow]Browser is open.[/bold yellow]")
        console.print("Fill out every field on the form (don't click Submit).")
        console.print("Then come back here and press Enter to capture all values.")
        console.print("Press 'q' + Enter to abort without saving.")
        console.print("=" * 70)
        ans = input("> ").strip().lower()

        if ans == "q":
            console.print("[yellow]Aborted, nothing saved.[/yellow]")
            browser.close()
            return

        # ── Diagnostic: what URL are we capturing from, and how many form
        # elements does the page even have?
        try:
            current_url = page.url
            counts = page.evaluate("""() => {
                return {
                    inputs: document.querySelectorAll('input').length,
                    textareas: document.querySelectorAll('textarea').length,
                    selects: document.querySelectorAll('select').length,
                    react_combos: document.querySelectorAll(
                        'div[class*="-control"], div.select__control, '+
                        '[role="combobox"], [aria-haspopup="listbox"]'
                    ).length,
                    iframes: document.querySelectorAll('iframe').length,
                };
            }""")
            console.print(f"[dim]Current URL: {current_url}[/dim]")
            console.print(f"[dim]DOM counts: {counts}[/dim]")
            if counts.get("iframes", 0) > 0:
                console.print(
                    "[yellow]Note: page has iframes — if the form is inside an iframe,"
                    " capture may not see it. Try opening the form directly.[/yellow]"
                )
        except Exception as e:
            console.print(f"[red]Diagnostic check failed: {e}[/red]")

        captured = page.evaluate(CAPTURE_JS)
        console.print(f"\n[green]Captured {len(captured)} fields[/green]")

        # Merge into the global library
        existing = learned_lib.load()
        for field in captured:
            learned_lib.remember(
                label=field["label"],
                value=field["value"],
                field_type=field["type"],
                options=field.get("options_seen", []),
                portal=portal_hint,
                learned=existing,
            )
        learned_lib.save(existing)

        console.print(f"[green]Library now has {len(existing)} unique field labels[/green]")
        console.print(f"Saved to {learned_lib.LEARNED_PATH}")

        # Print summary of what was learned this session
        console.print("\n[bold]Captured this session:[/bold]")
        for field in captured[:30]:
            v = field["value"][:60]
            console.print(f"  • [cyan]{field['label'][:60]}[/cyan] = {v}")
        if len(captured) > 30:
            console.print(f"  … and {len(captured) - 30} more")

        time.sleep(2)
        browser.close()


@app.command()
def doctor():
    """Verify env + dependencies are correctly configured."""
    issues = []
    required = ["ANTHROPIC_API_KEY"]
    try:
        import yaml
        cfg = yaml.safe_load(open("config.yaml"))
        if cfg.get("enrichment", {}).get("enabled", True):
            required.append("APOLLO_API_KEY")
    except Exception:
        pass
    for var in required:
        if not os.getenv(var):
            issues.append(f"Missing env var: {var}")
    sa = os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE")
    if sa and not Path(sa).exists():
        issues.append(f"GOOGLE_SERVICE_ACCOUNT_FILE points to missing file: {sa}")
    if not Path("data").exists():
        Path("data").mkdir()
    if issues:
        console.print("[red]Setup issues:[/red]")
        for i in issues:
            console.print(f"  • {i}")
        raise typer.Exit(1)
    console.print("[green]All required env vars present.[/green]")


if __name__ == "__main__":
    app()