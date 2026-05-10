"""Generate a tailored resume for a specific job."""

from __future__ import annotations
import logging
from pathlib import Path
from agent.llm import chat
from agent.models import Job
from agent.prompts import RESUME_TAILOR_SYSTEM
from tailor.pdf_converter import md_to_pdf

log = logging.getLogger(__name__)


def tailor(resume_text: str, profile: dict, job: Job, out_dir: Path) -> Path:
    user_msg = (
        f"CANDIDATE PROFILE:\n{profile}\n\n"
        f"MASTER RESUME (markdown):\n{resume_text}\n\n"
        f"JOB:\nCompany: {job.company}\nTitle: {job.title}\n"
        f"Location: {job.location}\nDescription:\n{job.description[:6000]}"
    )
    md = chat(RESUME_TAILOR_SYSTEM, user_msg, max_tokens=4000)
    out_dir.mkdir(parents=True, exist_ok=True)
    safe_company = "".join(c for c in job.company if c.isalnum() or c in "-_") or "company"
    md_path = out_dir / f"resume_{safe_company}_{job.id}.md"
    md_path.write_text(md)
    log.info("Tailored resume markdown written to %s", md_path)
    try:
        pdf_path = md_to_pdf(md_path, kind="resume")
        return pdf_path
    except Exception as e:
        log.warning("PDF conversion failed for %s, falling back to .md: %s", md_path, e)
        return md_path