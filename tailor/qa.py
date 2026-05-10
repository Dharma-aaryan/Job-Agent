"""Answer free-form application questions using the candidate profile + answer library."""

from __future__ import annotations
import json
import logging
from pathlib import Path
from agent.llm import chat
from agent.models import Job
from agent.prompts import QA_ANSWERER_SYSTEM

log = logging.getLogger(__name__)


def load_answer_library(path: Path) -> dict:
    """The answer library is a simple JSON file: {"why this company": "...", ...}."""
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "why are you interested": "I'm drawn to teams shipping production AI...",
            "biggest accomplishment": "...",
            "willing to relocate": "Yes, for the right opportunity.",
        }, indent=2))
        log.info("Created starter answer library at %s -- edit it!", path)
    try:
        return json.loads(path.read_text())
    except Exception as e:
        log.warning("Bad answer library JSON: %s", e)
        return {}


def answer(question: str, resume_text: str, profile: dict, job: Job, library: dict) -> str:
    payload = {
        "question": question,
        "candidate_profile": profile,
        "candidate_resume_excerpt": resume_text[:3000],
        "answer_library": library,
        "job": {"company": job.company, "title": job.title, "description": job.description[:3000]},
    }
    return chat(QA_ANSWERER_SYSTEM, json.dumps(payload), max_tokens=600, model="cheap").strip()
