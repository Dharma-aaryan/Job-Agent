"""Pydantic models shared across the agent."""

from __future__ import annotations
from datetime import datetime
from enum import Enum
from typing import Optional
from pydantic import BaseModel, Field


class JobSource(str, Enum):
    GREENHOUSE = "greenhouse"
    LEVER = "lever"
    ASHBY = "ashby"
    YC = "ycombinator"
    INDEED = "indeed"
    LINKEDIN = "linkedin"
    CUSTOM = "custom"


class ApplicationStatus(str, Enum):
    DISCOVERED = "discovered"
    SCORED = "scored"
    TAILORED = "tailored"
    READY = "ready"
    SUBMITTED = "submitted"
    FAILED = "failed"
    SKIPPED = "skipped"
    NEEDS_HUMAN = "needs_human"


class Job(BaseModel):
    """Normalized job posting."""
    id: str                              # stable hash from source+url
    source: JobSource
    company: str
    title: str
    location: str = ""
    remote: bool = False
    url: str
    apply_url: Optional[str] = None
    description: str = ""
    posted_at: Optional[datetime] = None
    salary_min: Optional[int] = None
    salary_max: Optional[int] = None
    raw: dict = Field(default_factory=dict)


class FitScore(BaseModel):
    score: float = Field(ge=0.0, le=1.0)
    reasoning: str
    matched_skills: list[str] = Field(default_factory=list)
    gaps: list[str] = Field(default_factory=list)


class TailoredApplication(BaseModel):
    job_id: str
    resume_path: str
    cover_letter_path: str
    qa_pairs: dict[str, str] = Field(default_factory=dict)


class Application(BaseModel):
    job: Job
    status: ApplicationStatus
    fit: Optional[FitScore] = None
    tailored: Optional[TailoredApplication] = None
    submitted_at: Optional[datetime] = None
    error: Optional[str] = None


class Contact(BaseModel):
    """A person we'd like to reach about a role."""
    company: str
    company_domain: str
    name: str
    title: str
    email: Optional[str] = None
    email_verified: bool = False
    linkedin_url: Optional[str] = None
    associated_job_id: Optional[str] = None
    found_at: datetime = Field(default_factory=datetime.utcnow)
