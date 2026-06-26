"""Job-board scraping via python-jobspy (LinkedIn, Indeed, ZipRecruiter,
Glassdoor, Google Jobs).

jobspy is called once per (search term x employment type) combination because
its job_type parameter accepts a single value. Boards that fail (rate limits,
layout changes) are skipped — a partial result beats no result.
"""
from __future__ import annotations

import logging
import math

from ..models import Job, SearchCriteria

log = logging.getLogger("jobapplier.boards")

SITES = ["indeed", "linkedin", "zip_recruiter", "glassdoor", "google"]

# UI employment-type values -> jobspy job_type values
_JOBSPY_TYPES = {
    "fulltime": "fulltime",
    "parttime": "parttime",
    "contract": "contract",
    "internship": "internship",
}


def _norm(value) -> str | None:
    """NaN-safe string conversion for pandas cells."""
    if value is None:
        return None
    if isinstance(value, float) and math.isnan(value):
        return None
    s = str(value).strip()
    return s or None


def _num(value) -> float | None:
    if value is None:
        return None
    try:
        f = float(value)
        return None if math.isnan(f) else f
    except (TypeError, ValueError):
        return None


def scrape_boards(criteria: SearchCriteria, search_terms: list[str],
                  progress_cb=None) -> list[Job]:
    from jobspy import scrape_jobs  # heavy import — defer to call time

    remote_only = criteria.arrangements == ["remote"]
    job_types = [_JOBSPY_TYPES[t] for t in criteria.employment_types
                 if t in _JOBSPY_TYPES] or [None]

    # Google Jobs ignores most structured params and needs a rich query string.
    location_suffix = (
        " remote" if remote_only
        else f" near {criteria.location}" if criteria.location else ""
    )

    jobs: list[Job] = []
    seen_urls: set[str] = set()
    total = len(search_terms) * len(job_types)
    done = 0

    for term in search_terms:
        for job_type in job_types:
            done += 1
            if progress_cb:
                progress_cb(done, total, term)
            try:
                df = scrape_jobs(
                    site_name=SITES,
                    search_term=term,
                    google_search_term=f"{term} jobs{location_suffix}",
                    location=criteria.location or None,
                    distance=criteria.radius_miles,
                    is_remote=remote_only,
                    job_type=job_type,
                    results_wanted=criteria.results_per_board,
                    hours_old=24 * 14,  # last two weeks
                    country_indeed="USA",
                    verbose=0,
                )
            except Exception:
                log.exception("scrape failed for term=%r type=%r", term, job_type)
                continue

            for _, row in df.iterrows():
                url = _norm(row.get("job_url"))
                title = _norm(row.get("title"))
                company = _norm(row.get("company"))
                if not url or not title or url in seen_urls:
                    continue
                seen_urls.add(url)

                smin, smax = _num(row.get("min_amount")), _num(row.get("max_amount"))
                interval = _norm(row.get("interval"))
                # normalize hourly figures to annual for filtering/display
                if interval == "hourly":
                    smin = smin * 2080 if smin else None
                    smax = smax * 2080 if smax else None
                salary_text = None
                if smin or smax:
                    lo = f"${smin:,.0f}" if smin else "?"
                    hi = f"${smax:,.0f}" if smax else "?"
                    salary_text = f"{lo} - {hi}/yr"

                is_remote = row.get("is_remote")
                remote = "remote" if is_remote is True else (
                    "onsite" if is_remote is False else None)

                jobs.append(Job(
                    title=title[:200],
                    company=(company or "Unknown")[:120],
                    location=_norm(row.get("location")),
                    salary_min=smin,
                    salary_max=smax,
                    salary_text=salary_text,
                    job_type=_norm(row.get("job_type")),
                    remote=remote,
                    url=url,
                    source=_norm(row.get("site")) or "board",
                    description=(_norm(row.get("description")) or "")[:1500] or None,
                ))
    return jobs


def filter_jobs(jobs: list[Job], criteria: SearchCriteria) -> list[Job]:
    """Apply hard filters the boards couldn't. Blank criteria = no filter.
    Jobs with unknown salary/arrangement are KEPT (we don't drop on missing data).
    """
    out = []
    for j in jobs:
        if criteria.salary_min and j.salary_max and j.salary_max < criteria.salary_min:
            continue
        if criteria.salary_max and j.salary_min and j.salary_min > criteria.salary_max * 1.5:
            continue  # clearly above the band the user wants
        if criteria.arrangements and j.remote and j.remote not in criteria.arrangements:
            # only drop when we positively know the arrangement conflicts
            if not ("hybrid" in criteria.arrangements and j.remote == "onsite"):
                continue
        out.append(j)
    return out
