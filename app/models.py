"""Pydantic models shared across the API, pipeline, and AI layers."""
from __future__ import annotations

from typing import Optional
from pydantic import BaseModel, Field


class SearchCriteria(BaseModel):
    """Everything the user enters in the UI. All fields optional — blank
    fields are ignored and treated as 'no constraint'."""

    linkedin_url: Optional[str] = None
    profile_text: Optional[str] = None  # pasted resume / profile text (optional)

    salary_min: Optional[int] = None
    salary_max: Optional[int] = None

    # work arrangement: any subset of ["remote", "hybrid", "onsite"]
    arrangements: list[str] = Field(default_factory=list)
    # employment type: any subset of ["fulltime", "parttime", "contract", "internship"]
    employment_types: list[str] = Field(default_factory=list)

    location: Optional[str] = None
    radius_miles: int = 25

    interests: Optional[str] = None  # free-text description of interesting work

    results_per_board: int = 25
    use_ai: bool = True


class Job(BaseModel):
    id: Optional[int] = None
    search_id: Optional[int] = None
    title: str
    company: str
    location: Optional[str] = None
    salary_min: Optional[float] = None
    salary_max: Optional[float] = None
    salary_text: Optional[str] = None
    job_type: Optional[str] = None
    remote: Optional[str] = None  # remote / hybrid / onsite / unknown
    url: str
    source: str  # linkedin / indeed / zip_recruiter / glassdoor / google / company_site
    score: Optional[int] = None  # 0-100 AI relevance score
    score_reason: Optional[str] = None
    description: Optional[str] = None
    # Application pipeline status — the hook for future auto-apply:
    # found -> queued -> applying -> applied / failed / skipped
    status: str = "found"


class SearchStatus(BaseModel):
    id: int
    status: str  # pending / running / done / error
    progress: int  # 0-100
    message: str
    job_count: int = 0


class ApplicationProfile(BaseModel):
    """Everything the auto-apply engine needs to fill an application form."""
    first_name: str = ""
    last_name: str = ""
    email: str = ""
    phone: str = ""
    location: str = ""           # city, state
    linkedin_url: str = ""
    website: str = ""            # portfolio / GitHub
    current_company: str = ""
    resume_path: str = ""        # set via the resume upload endpoint
    resume_text: str = ""        # text extracted from the uploaded resume
    work_authorized: bool = True
    needs_sponsorship: bool = False
    notes: str = ""              # extra context the AI may use to answer custom questions
    auto_submit: bool = False    # False = fill only, leave submit to the user
    include_cover_letters: bool = True  # AI-tailored letters in cover-letter fields

    def complete(self) -> bool:
        return bool(self.first_name and self.last_name and self.email)
