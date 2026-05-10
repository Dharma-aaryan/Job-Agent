"""Thin wrapper around Anthropic's API used everywhere we need an LLM.

Model tiers:
- DEFAULT_MODEL (Sonnet): used for resume tailoring + cover letters where quality matters
- CHEAP_MODEL (Haiku): used for fit scoring + Q&A where 'good enough' is fine

Haiku is ~10x cheaper than Sonnet, which matters when fit-scoring thousands of jobs.
"""

from __future__ import annotations
import json
import os
import re
from typing import Optional
from anthropic import Anthropic
from tenacity import retry, stop_after_attempt, wait_exponential

_client: Optional[Anthropic] = None


def extract_json(raw: str) -> dict:
    """Pull the first JSON object out of an LLM response, tolerant of markdown
    code fences and surrounding prose."""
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


def client() -> Anthropic:
    global _client
    if _client is None:
        key = os.getenv("ANTHROPIC_API_KEY")
        if not key:
            raise RuntimeError("ANTHROPIC_API_KEY not set in environment")
        _client = Anthropic(api_key=key)
    return _client


def default_model() -> str:
    return os.getenv("ANTHROPIC_MODEL", "claude-sonnet-4-6")


def cheap_model() -> str:
    return os.getenv("ANTHROPIC_CHEAP_MODEL", "claude-haiku-4-5-20251001")


@retry(stop=stop_after_attempt(3), wait=wait_exponential(min=2, max=20))
def chat(system: str, user: str, max_tokens: int = 2000,
         model: Optional[str] = None) -> str:
    """Single-turn chat. Pass model='cheap' to use Haiku for cost-sensitive tasks."""
    if model is None or model == "default":
        chosen = default_model()
    elif model == "cheap":
        chosen = cheap_model()
    else:
        chosen = model
    resp = client().messages.create(
        model=chosen,
        max_tokens=max_tokens,
        system=system,
        messages=[{"role": "user", "content": user}],
    )
    parts = []
    for block in resp.content:
        if getattr(block, "type", None) == "text":
            parts.append(block.text)
    return "\n".join(parts).strip()
