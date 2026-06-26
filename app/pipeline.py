"""Search pipeline — runs in a background thread per search request.

Stages:
  1. Build search plan (AI: profile lookup + term generation, or heuristic)
  2. Scrape job boards (jobspy: LinkedIn / Indeed / ZipRecruiter / Glassdoor / Google)
  3. AI company discovery (web-search agent over careers pages)
  4. Hard filters (salary band, work arrangement)
  5. AI relevance scoring
"""
from __future__ import annotations

import logging
import threading

from . import ai, database
from .models import SearchCriteria
from .scrapers import boards

log = logging.getLogger("jobapplier.pipeline")


def start_search(search_id: int, criteria: SearchCriteria) -> None:
    t = threading.Thread(target=_run, args=(search_id, criteria), daemon=True)
    t.start()


def _run(search_id: int, criteria: SearchCriteria) -> None:
    def update(progress: int, message: str):
        database.update_search(search_id, status="running",
                               progress=progress, message=message)

    try:
        ai.reset_usage()
        # Use the uploaded resume's text as the candidate profile for this
        # search when no inline text was provided.
        if not criteria.profile_text:
            criteria.profile_text = database.get_profile().resume_text or None
        # 1. search plan
        update(5, "Building search plan" +
               (" (analyzing profile with AI)…" if ai.ai_available() and criteria.use_ai else "…"))
        plan = ai.build_search_plan(criteria)
        terms = plan["search_terms"]
        update(15, f"Searching boards for: {', '.join(terms)}")

        # 2. job boards (15% -> 60% of the progress bar)
        def board_progress(done, total, term):
            pct = 15 + int(45 * done / max(total, 1))
            update(pct, f"Scraping boards ({done}/{total}): “{term}”")

        board_jobs = boards.scrape_boards(criteria, terms, progress_cb=board_progress)
        log.info("boards returned %d jobs", len(board_jobs))

        # 3. company discovery agent — the priority channel
        company_jobs = []
        discovery_signal = criteria.interests or criteria.profile_text
        if criteria.use_ai and ai.ai_available() and discovery_signal:
            update(65, "AI agent searching company career sites (this is the "
                   "thorough part — give it a minute)…")
            company_jobs = ai.discover_company_jobs(criteria, plan)
            log.info("company discovery returned %d jobs", len(company_jobs))

        # 4. filter + store
        update(80, "Filtering results…")
        kept = boards.filter_jobs(board_jobs, criteria) + company_jobs
        inserted = database.insert_jobs(search_id, kept)

        # 5. AI scoring
        scores = {}
        scoring_attempted = criteria.use_ai and ai.ai_available() and inserted
        if scoring_attempted:
            update(85, f"Scoring {inserted} jobs for relevance…")
            stored = database.get_jobs(search_id)
            scores = ai.score_jobs(stored, criteria, plan)
            if scores:
                database.update_job_scores(scores)

        message = f"Found {inserted} jobs"
        if company_jobs:
            message += f" ({len(company_jobs)} via AI company discovery)"
        if scoring_attempted and not scores:
            message += " — AI scoring failed (check API credits / server log); results shown unscored"
        if criteria.use_ai and ai.ai_available():
            message += f" · ~${ai.usage_cost():.2f} API usage"
        database.update_search(search_id, status="done", progress=100, message=message)
    except Exception as exc:
        log.exception("search %s failed", search_id)
        database.update_search(search_id, status="error", progress=100,
                               message=f"Search failed: {exc}")
