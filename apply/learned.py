"""Learned-answers library.

Stores label -> answer mappings the user has filled in manually. Used by
the apply flow to skip the LLM for any field whose label we've already
seen, and as a fallback for fields the LLM skips.

Storage: data/learned_answers.json
Format:
  {
    "learned": {
      "<normalized label>": {
        "value": "Yes",
        "type": "select" | "text" | "radio" | "checkbox" | "textarea" | "combobox" | "tel",
        "options_seen": ["Yes", "No"],
        "last_seen": "2026-04-27T...",
        "examples": ["sofi", "stripe"]
      }
    }
  }
"""

from __future__ import annotations
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Optional

LEARNED_PATH = Path("data/learned_answers.json")


def normalize_label(s: str) -> str:
    """Make labels comparable across forms.
    'Are you authorized to work in the U.S.?' and 'are you authorized to work in the US?'
    should match.
    """
    if not s:
        return ""
    s = s.lower()
    # Strip ALL non-alphanumeric except whitespace, then collapse whitespace.
    # This kills punctuation (?, ., commas, parens, brackets) so variants merge.
    s = re.sub(r"[^a-z0-9\s]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def load() -> dict:
    if not LEARNED_PATH.exists():
        return {}
    try:
        data = json.loads(LEARNED_PATH.read_text())
        return data.get("learned", {})
    except Exception:
        return {}


def save(learned: dict) -> None:
    LEARNED_PATH.parent.mkdir(parents=True, exist_ok=True)
    LEARNED_PATH.write_text(json.dumps({"learned": learned}, indent=2))


def lookup(label: str, learned: dict) -> Optional[dict]:
    """Return the learned entry for a label, or None.
    Tries exact normalized match first, then prefix match.
    """
    if not label or not learned:
        return None
    key = normalize_label(label)
    if key in learned:
        return learned[key]
    # Prefix match — e.g. label "First name *" matches stored "first name"
    for stored_key, entry in learned.items():
        if key.startswith(stored_key) or stored_key.startswith(key):
            # Avoid trivial matches on very short keys
            if len(stored_key) >= 3:
                return entry
    return None


def remember(label: str, value: str, field_type: str, options: list[str],
             portal: str, learned: dict) -> None:
    """Update the library with a new (label, value) observation."""
    if not label or not value:
        return
    key = normalize_label(label)
    if not key:
        return
    existing = learned.get(key, {"examples": []})
    examples = existing.get("examples", [])
    if portal and portal not in examples:
        examples = (examples + [portal])[-10:]   # keep last 10
    learned[key] = {
        "value": value,
        "type": field_type,
        "options_seen": options or existing.get("options_seen", []),
        "last_seen": datetime.utcnow().isoformat(),
        "examples": examples,
    }
