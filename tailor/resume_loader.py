"""Read the user's master resume from PDF or DOCX once at startup."""

from __future__ import annotations
import logging
from pathlib import Path
from pypdf import PdfReader
import docx

log = logging.getLogger(__name__)


def load_resume(path: str | Path) -> str:
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"Resume not found at {p}. Drop your PDF/DOCX there.")
    if p.suffix.lower() == ".pdf":
        reader = PdfReader(str(p))
        return "\n".join((page.extract_text() or "") for page in reader.pages).strip()
    if p.suffix.lower() in {".docx", ".doc"}:
        d = docx.Document(str(p))
        return "\n".join(para.text for para in d.paragraphs).strip()
    if p.suffix.lower() in {".md", ".txt"}:
        return p.read_text().strip()
    raise ValueError(f"Unsupported resume format: {p.suffix}")
