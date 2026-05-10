"""SQLite tracker for jobs, applications, and contacts.

Why SQLite: zero setup, the agent's data is small (thousands of rows max),
and it gives us idempotency + dedup for free.
"""

from __future__ import annotations
import json
import logging
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Iterable
from agent.models import Application, ApplicationStatus, Contact, Job

log = logging.getLogger(__name__)
DEFAULT_DB = Path("data/agent.db")


SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    company TEXT NOT NULL,
    title TEXT NOT NULL,
    location TEXT,
    url TEXT NOT NULL,
    apply_url TEXT,
    description TEXT,
    discovered_at TEXT NOT NULL,
    raw_json TEXT
);

CREATE TABLE IF NOT EXISTS applications (
    job_id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    fit_score REAL,
    resume_path TEXT,
    cover_letter_path TEXT,
    submitted_at TEXT,
    error TEXT,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(job_id) REFERENCES jobs(id)
);

CREATE TABLE IF NOT EXISTS contacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company TEXT NOT NULL,
    company_domain TEXT,
    name TEXT,
    title TEXT,
    email TEXT,
    email_verified INTEGER DEFAULT 0,
    linkedin_url TEXT,
    associated_job_id TEXT,
    found_at TEXT NOT NULL,
    UNIQUE(company, name, email)
);

CREATE INDEX IF NOT EXISTS idx_apps_status ON applications(status);
CREATE INDEX IF NOT EXISTS idx_contacts_company ON contacts(company);
"""


@contextmanager
def conn(path: Path = DEFAULT_DB):
    path.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(str(path), timeout=30.0)
    c.row_factory = sqlite3.Row
    # WAL allows the running agent to keep writing while `status` reads.
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA busy_timeout=10000")
    try:
        c.executescript(SCHEMA)
        yield c
        c.commit()
    finally:
        c.close()


def upsert_job(c: sqlite3.Connection, job: Job) -> bool:
    """Returns True if newly inserted, False if already known."""
    cur = c.execute("SELECT 1 FROM jobs WHERE id = ?", (job.id,))
    if cur.fetchone():
        return False
    c.execute(
        """INSERT INTO jobs (id, source, company, title, location, url, apply_url,
                              description, discovered_at, raw_json)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (job.id, job.source.value, job.company, job.title, job.location, job.url,
         job.apply_url, job.description, datetime.utcnow().isoformat(),
         json.dumps(job.raw)),
    )
    c.commit()
    return True


def set_status(c: sqlite3.Connection, app: Application) -> None:
    c.execute(
        """INSERT INTO applications (job_id, status, fit_score, resume_path,
                                      cover_letter_path, submitted_at, error, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(job_id) DO UPDATE SET
               status=excluded.status,
               fit_score=excluded.fit_score,
               resume_path=excluded.resume_path,
               cover_letter_path=excluded.cover_letter_path,
               submitted_at=excluded.submitted_at,
               error=excluded.error,
               updated_at=excluded.updated_at""",
        (
            app.job.id,
            app.status.value,
            app.fit.score if app.fit else None,
            app.tailored.resume_path if app.tailored else None,
            app.tailored.cover_letter_path if app.tailored else None,
            app.submitted_at.isoformat() if app.submitted_at else None,
            app.error,
            datetime.utcnow().isoformat(),
        ),
    )
    c.commit()


def count_submitted(c: sqlite3.Connection) -> int:
    cur = c.execute("SELECT COUNT(*) FROM applications WHERE status = ?", (ApplicationStatus.SUBMITTED.value,))
    return cur.fetchone()[0]


def submitted_jobs_pending_enrichment(c: sqlite3.Connection) -> list[dict]:
    """Submitted jobs whose company has no contacts logged yet."""
    cur = c.execute(
        """SELECT j.id, j.company, j.url FROM applications a
           JOIN jobs j ON j.id = a.job_id
           WHERE a.status = ?
             AND NOT EXISTS (SELECT 1 FROM contacts c WHERE c.associated_job_id = j.id)""",
        (ApplicationStatus.SUBMITTED.value,),
    )
    return [dict(r) for r in cur.fetchall()]


def insert_contacts(c: sqlite3.Connection, contacts: Iterable[Contact]) -> int:
    n = 0
    for k in contacts:
        try:
            c.execute(
                """INSERT OR IGNORE INTO contacts
                   (company, company_domain, name, title, email, email_verified,
                    linkedin_url, associated_job_id, found_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (k.company, k.company_domain, k.name, k.title, k.email,
                 1 if k.email_verified else 0, k.linkedin_url, k.associated_job_id,
                 k.found_at.isoformat()),
            )
            n += c.total_changes - n
        except sqlite3.IntegrityError:
            pass
    c.commit()
    return n