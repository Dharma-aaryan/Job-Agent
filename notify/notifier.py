"""Lightweight notifications. Slack webhook + console for now."""

from __future__ import annotations
import logging
import os
import httpx

log = logging.getLogger(__name__)


def send_slack(text: str) -> None:
    url = os.getenv("SLACK_WEBHOOK_URL")
    if not url:
        return
    try:
        httpx.post(url, json={"text": text}, timeout=10)
    except Exception as e:
        log.warning("Slack notify failed: %s", e)


def summary(applied: int, skipped: int, contacts: int) -> str:
    return (f"Job-agent run complete:\n"
            f"  • Applied: {applied}\n"
            f"  • Skipped: {skipped}\n"
            f"  • New contacts: {contacts}")
