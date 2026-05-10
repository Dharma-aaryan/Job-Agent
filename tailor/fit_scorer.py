"""Score how well a candidate matches a job before spending tokens tailoring."""

from __future__ import annotations
import json
import logging
import re
from agent.llm import chat
from agent.models import FitScore, Job
from agent.prompts import FIT_SCORER_SYSTEM

log = logging.getLogger(__name__)


def _extract_json(raw: str) -> dict:
    """Pull the first JSON object out of an LLM response, even when wrapped in
    markdown code fences or surrounded by prose."""
    if not raw or not raw.strip():
        raise ValueError("empty response")
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", raw, re.DOTALL)
    if fenced:
        return json.loads(fenced.group(1))
    start = raw.find("{")
    end = raw.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise ValueError(f"no JSON object found in response: {raw[:200]!r}")
    return json.loads(raw[start:end + 1])


def score(resume_text: str, profile: dict, job: Job) -> FitScore:
    payload = {
        "candidate_profile": profile,
        "candidate_resume": resume_text[:8000],
        "job": {
            "company": job.company,
            "title": job.title,
            "location": job.location,
            "description": job.description[:6000],
        },
    }
    raw = chat(FIT_SCORER_SYSTEM, json.dumps(payload), max_tokens=600, model="cheap")
    try:
        data = _extract_json(raw)
        return FitScore(**data)
    except Exception as e:
        log.warning("Could not parse fit JSON for %s/%s: %s | raw=%r",
                    job.company, job.title, e, raw[:300])
        return FitScore(score=0.0, reasoning=f"Parser error: {e}", matched_skills=[], gaps=[])