"""Google Sheets sync.

Two tabs:
- "Applications" — every job the agent applies to (logged in real time).
- "Contacts"     — Apollo/Hunter results once enrichment is enabled.

Setup:
1. Create a Google Cloud project, enable the Sheets API + Drive API.
2. Create a Service Account, download its JSON key.
3. Save the JSON path in .env as GOOGLE_SERVICE_ACCOUNT_FILE.
4. Open your target Google Sheet, click Share, paste the service account email,
   give it Editor access.
5. Put the sheet ID (from its URL) in .env as GOOGLE_SHEET_ID.
"""

from __future__ import annotations
import logging
import os
from datetime import datetime
from typing import Iterable, Optional
import gspread
from agent.models import Contact

log = logging.getLogger(__name__)

CONTACTS_HEADER = ["Found At", "Company", "Domain", "Name", "Title", "Email",
                   "Verified", "LinkedIn", "Job ID", "Outreach Sent (Y/N)", "Notes"]
APPLICATIONS_HEADER = ["Company", "Application Status"]


def _client() -> gspread.Client:
    sa_file = os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE")
    if not sa_file or not os.path.exists(sa_file):
        raise RuntimeError(f"Service account JSON not found at {sa_file}")
    return gspread.service_account(filename=sa_file)


def _open_sheet():
    sheet_id = os.getenv("GOOGLE_SHEET_ID")
    if not sheet_id:
        raise RuntimeError("GOOGLE_SHEET_ID not set")
    return _client().open_by_key(sheet_id)


def _ensure_tab(sh, tab: str, header: list[str]):
    try:
        ws = sh.worksheet(tab)
    except gspread.WorksheetNotFound:
        ws = sh.add_worksheet(title=tab, rows=1000, cols=max(len(header), 5))
    existing = ws.row_values(1) if ws.row_count else []
    if existing != header:
        ws.update("A1", [header])
        ws.format(f"A1:{chr(64 + len(header))}1", {"textFormat": {"bold": True}})
    return ws


def ensure_template(applications_tab: str = "Applications",
                    contacts_tab: str = "Contacts") -> None:
    """Idempotent: create both tabs with headers if they don't exist."""
    try:
        sh = _open_sheet()
        _ensure_tab(sh, applications_tab, APPLICATIONS_HEADER)
        _ensure_tab(sh, contacts_tab, CONTACTS_HEADER)
        log.info("Sheet template ready (%s + %s)", applications_tab, contacts_tab)
    except Exception as e:
        log.warning("Could not initialize Sheet template: %s", e)


def append_application(company: str, status: str,
                       tab: str = "Applications") -> None:
    """Append a single row to the Applications tab."""
    try:
        sh = _open_sheet()
        ws = _ensure_tab(sh, tab, APPLICATIONS_HEADER)
        ws.append_row([company, status], value_input_option="USER_ENTERED")
    except Exception as e:
        log.warning("Sheet application log failed for %s: %s", company, e)


def append_contacts(contacts: Iterable[Contact], tab: str = "Contacts") -> int:
    sh = _open_sheet()
    ws = _ensure_tab(sh, tab, CONTACTS_HEADER)
    rows = []
    for k in contacts:
        rows.append([
            k.found_at.isoformat(),
            k.company,
            k.company_domain,
            k.name,
            k.title,
            k.email or "",
            "Y" if k.email_verified else "N",
            k.linkedin_url or "",
            k.associated_job_id or "",
            "",
            "",
        ])
    if rows:
        ws.append_rows(rows, value_input_option="USER_ENTERED")
    log.info("Synced %d contacts to %r", len(rows), tab)
    return len(rows)
