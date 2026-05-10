# Job Agent

Agentic AI that discovers jobs, tailors a resume + cover letter for each, applies through the company's portal (with human approval), and pulls recruiter/hiring-manager contacts from Apollo into a Google Sheet.

## What it does

1. **Discover** — pulls jobs from Greenhouse, Lever, Ashby, YC Work at a Startup, plus optional Indeed/LinkedIn public listings and custom careers pages you list in `config.yaml`.
2. **Filter** — drops anything that doesn't match your titles, location, or required keywords.
3. **Score fit** — Claude scores how well each role matches your resume (0–1). Low-score roles are skipped without spending tokens on tailoring.
4. **Tailor** — generates a per-job resume (markdown) and cover letter using only the experience that's actually in your master resume.
5. **Apply** — opens the application portal in Playwright, fills fields, uploads docs, answers questions from your answer library. Pauses for human approval before clicking Submit (configurable).
6. **Enrich** — every N applications, queries Apollo for recruiters/EMs/hiring managers at those companies and appends them to your Google Sheet for manual outreach.

## Setup

```bash
cd job-agent
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
playwright install chromium

cp .env.example .env
# Fill in ANTHROPIC_API_KEY, APOLLO_API_KEY, Google service account path + sheet ID
```

Drop your master resume at `data/resume.pdf` (or `.docx` / `.md`).

Edit `config.yaml`:

- Replace `profile.*` with your real info.
- Replace the example company tokens under `sources.greenhouse`, `sources.lever`, `sources.ashby` with the boards you actually want to monitor. (Find tokens at `boards.greenhouse.io/<token>`, `jobs.lever.co/<slug>`, `jobs.ashbyhq.com/<slug>`.)
- Set `applications.dry_run: false` only when you're ready to submit for real.

For Google Sheets: create a Google Cloud service account, download its JSON key, share your target sheet with the service account's email (Editor access), and put both the JSON path and sheet ID in `.env`.

## Running

```bash
python main.py doctor          # Verify env + deps
python main.py discover        # Just fetch jobs into the local DB
python main.py run             # Full pipeline (dry-run by default)
python main.py enrich          # Manually trigger Apollo for applied companies
python main.py status          # Show counts
```

Recommended first run: `dry_run: true`, `require_human_approval: true`. Check the screenshots in `data/screenshots/` and the tailored docs in `data/tailored/` before letting the agent submit anything for real.

## Architecture

```
main.py                          CLI entry (typer)
agent/
  orchestrator.py                Main discover -> score -> tailor -> apply -> enrich loop
  models.py                      Pydantic models (Job, Application, Contact, ...)
  llm.py                         Anthropic wrapper with retries
  prompts.py                     System prompts for fit scoring, tailoring, Q&A
sources/
  greenhouse.py / lever.py / ashby.py / ycombinator.py
  custom_pages.py                LLM-assisted scraper for non-standard career pages
  indeed.py / linkedin.py        Best-effort, off by default (anti-bot risk)
tailor/
  resume_loader.py               PDF/DOCX/MD reader
  fit_scorer.py                  LLM 0-1 score before spending tokens on tailoring
  resume_tailor.py               Generates per-job resume markdown
  cover_letter.py                Generates per-job cover letter
  qa.py                          Answer free-form application questions
apply/
  browser.py                     Playwright-based form filler with LLM field-mapper
enrichment/
  apollo.py                      Apollo /people/search + /people/match
storage/
  db.py                          SQLite (jobs, applications, contacts)
  sheets.py                      Google Sheets sync for the contact list
data/                            Resume, tailored docs, screenshots (gitignored)
```

## Caveats and warnings

- **LinkedIn auto-apply is risky**: the LinkedIn source uses only the public guest API, no login. Don't add credentials to this project — accounts get banned quickly. Rely on Apollo for contact data, which is what you said you'd do.
- **Indeed scraping can break**: they actively rotate their anti-bot logic. The RSS feed is the lowest-risk path but returns thin data. For production, plug in Adzuna or SerpAPI.
- **Apollo charges credits per email reveal** — keep `max_per_company` reasonable (default 5).
- **Always review tailored documents before submitting**. The LLM is prompted not to fabricate, but spot-check anyway.
- **Forms vary wildly**. The Playwright applier handles standard Greenhouse/Lever/Ashby/Workday well. Workday in particular is finicky; expect some `NEEDS_HUMAN` results that you handle manually.

## Extending

- New job source: add `sources/<name>.py` exposing `fetch(...)` returning `list[Job]`, then wire it into `orchestrator.discover_jobs`.
- New LLM provider: replace `agent/llm.py`. Everything else uses `chat(system, user)`.
- Different storage: swap `storage/sheets.py` for Notion, Airtable, or Postgres.
- Scheduled runs: wrap `python main.py run` in a cron entry, GitHub Action, or n8n workflow with an HTTP trigger.

## Outreach (manual, by design)

Once contacts land in your Google Sheet, you write the outreach yourself for now. Recommended workflow: filter the sheet to "Outreach Sent = N", draft 3–5 personal messages per session, paste your sent timestamp into the sheet to mark them done. When you're ready to automate this, add an `outreach/` module that uses the same `agent/llm.py` for personalization and either Gmail API or your domain's SMTP for sending.
