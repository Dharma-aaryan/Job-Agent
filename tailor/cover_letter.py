"""Generate a cover letter for a specific job."""

from __future__ import annotations
import logging
from pathlib import Path
from agent.llm import chat
from agent.models import Job
from agent.prompts import COVER_LETTER_SYSTEM
from tailor.pdf_converter import md_to_pdf

log = logging.getLogger(__name__)


def write(resume_text: str, profile: dict, job: Job, out_dir: Path) -> Path:
    user_msg = (
        f"CANDIDATE PROFILE:\n{profile}\n\n"
        f"MASTER RESUME:\n{resume_text[:5000]}\n\n"
        f"JOB:\nCompany: {job.company}\nTitle: {job.title}\n"
        f"Description:\n{job.description[:5000]}\n\n"
        f"Write the cover letter body now."
    )
    body = chat(COVER_LETTER_SYSTEM, user_msg, max_tokens=1200)
    out_dir.mkdir(parents=True, exist_ok=True)
    safe_company = "".join(c for c in job.company if c.isalnum() or c in "-_") or "company"
    md_path = out_dir / f"cover_{safe_company}_{job.id}.md"
    md_path.write_text(body)
    log.info("Cover letter markdown written to %s", md_path)
    try:
        pdf_path = md_to_pdf(md_path, kind="cover")
        return pdf_path
    except Exception as e:
        log.warning("PDF conversion failed for %s, falling back to .md: %s", md_path, e)
        return md_path