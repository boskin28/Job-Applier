"""AI layer — all Claude API usage lives here.

Three capabilities, each degrading gracefully when ANTHROPIC_API_KEY is unset:

1. build_search_plan()    — turn the user's profile + interests into concrete
                            job-board search terms (uses web search to look up
                            the LinkedIn profile when possible).
2. discover_company_jobs()— agentic web search: find companies matching the
                            user's interests near their location, fetch their
                            careers pages, and extract live postings.
3. score_jobs()           — relevance-score scraped jobs 0-100 against the
                            user's profile and interests.
"""
from __future__ import annotations

import json
import logging
import os
import re

from .models import Job, SearchCriteria

log = logging.getLogger("jobapplier.ai")

# Models are configurable via env vars. Defaults: Claude Sonnet 4.6 for every
# task — ~40% cheaper than Opus with negligible quality loss for search,
# scoring, and short writing. For maximum savings set JOBAPPLIER_FAST_MODEL to
# claude-haiku-4-5 (used by the high-volume scorer and form-answer helper); to
# restore top quality set both to claude-opus-4-8.
SMART_MODEL = os.environ.get("JOBAPPLIER_SMART_MODEL", "claude-sonnet-4-6")
FAST_MODEL = os.environ.get("JOBAPPLIER_FAST_MODEL", SMART_MODEL)

_client = None


def ai_available() -> bool:
    return bool(os.environ.get("ANTHROPIC_API_KEY"))


def _get_client():
    global _client
    if _client is None:
        import anthropic
        _client = anthropic.Anthropic()
    return _client


# Per-MTok rates by model; web search billed per request ($10 / 1000).
_RATES = {
    "claude-opus-4-8":   {"input": 5.0, "output": 25.0, "cache_read": 0.5,  "cache_write": 6.25},
    "claude-sonnet-4-6": {"input": 3.0, "output": 15.0, "cache_read": 0.3,  "cache_write": 3.75},
    "claude-haiku-4-5":  {"input": 1.0, "output": 5.0,  "cache_read": 0.1,  "cache_write": 1.25},
}

# Running $ spent since the last reset_usage(). One search runs at a time in
# practice; concurrent searches would share this counter (fine for local use).
_usage = {"cost": 0.0}


def reset_usage() -> None:
    _usage["cost"] = 0.0


def usage_cost() -> float:
    """Approximate $ spent on the API since the last reset."""
    return _usage["cost"]


def _create(client, **params):
    """messages.create via streaming — required for large max_tokens and
    safer for long tool-use turns; returns the complete Message.

    Adds automatic prompt caching (cheap re-reads of the conversation prefix
    on pause_turn continuations) and records cost for reporting."""
    params.setdefault("cache_control", {"type": "ephemeral"})
    with client.messages.stream(**params) as stream:
        message = stream.get_final_message()
    rates = _RATES.get(params.get("model"), _RATES["claude-sonnet-4-6"])
    u = message.usage
    cost = (
        (u.input_tokens or 0) * rates["input"]
        + (u.output_tokens or 0) * rates["output"]
        + (getattr(u, "cache_read_input_tokens", 0) or 0) * rates["cache_read"]
        + (getattr(u, "cache_creation_input_tokens", 0) or 0) * rates["cache_write"]
    ) / 1e6
    server_tools = getattr(u, "server_tool_use", None)
    if server_tools:
        cost += (getattr(server_tools, "web_search_requests", 0) or 0) * 0.01
    _usage["cost"] += cost
    return message


def _extract_json(text: str):
    """Pull the first JSON object/array out of a model response."""
    fenced = re.search(r"```(?:json)?\s*([\[{].*?[\]}])\s*```", text, re.DOTALL)
    if fenced:
        return json.loads(fenced.group(1))
    start = min((i for i in (text.find("{"), text.find("[")) if i != -1), default=-1)
    if start == -1:
        raise ValueError("no JSON found in model response")
    decoder = json.JSONDecoder()
    obj, _ = decoder.raw_decode(text[start:])
    return obj


def _criteria_summary(c: SearchCriteria) -> str:
    parts = []
    if c.linkedin_url:
        parts.append(f"LinkedIn profile: {c.linkedin_url}")
    if c.profile_text:
        parts.append(f"Pasted profile/resume:\n{c.profile_text[:6000]}")
    if c.interests:
        parts.append(f"What they find interesting: {c.interests}")
    if c.location:
        parts.append(f"Location: {c.location} (within {c.radius_miles} miles)")
    if c.arrangements:
        parts.append(f"Work arrangement: {', '.join(c.arrangements)}")
    if c.employment_types:
        parts.append(f"Employment type: {', '.join(c.employment_types)}")
    if c.salary_min or c.salary_max:
        parts.append(f"Salary range: {c.salary_min or 'any'} - {c.salary_max or 'any'} USD/yr")
    return "\n".join(parts) or "No information provided."


def build_search_plan(criteria: SearchCriteria) -> dict:
    """Returns {"search_terms": [...], "profile_summary": str}.

    Falls back to naive keyword extraction when AI is unavailable.
    """
    if not (criteria.use_ai and ai_available()):
        return _fallback_plan(criteria)

    client = _get_client()
    prompt = f"""You are helping someone find jobs. Here is what we know about them:

{_criteria_summary(criteria)}

Tasks:
1. If a LinkedIn profile URL was given, use web search to learn what you can
   about this person's public professional background (their roles, skills,
   industry). LinkedIn often blocks direct fetches — searching for the profile
   slug or name plus keywords is usually more effective. If nothing is
   findable, rely on the other information provided.
2. Produce 3-6 distinct job-board search terms (job titles / title+skill
   combinations) that would surface roles this person is qualified for AND
   would find interesting. Keep each term short (2-5 words) — these go into
   job-board search boxes.
3. Write a 2-4 sentence summary of the candidate for use by a downstream
   relevance scorer.

Respond with ONLY a JSON object:
{{"search_terms": ["...", "..."], "profile_summary": "..."}}"""

    try:
        messages = [{"role": "user", "content": prompt}]
        tools = [{"type": "web_search_20260209", "name": "web_search", "max_uses": 5}]
        for _ in range(5):  # pause_turn continuation loop
            response = _create(client,
                model=SMART_MODEL,
                max_tokens=16000,
                thinking={"type": "adaptive"},
                tools=tools,
                messages=messages,
            )
            if response.stop_reason == "pause_turn":
                messages = [messages[0], {"role": "assistant", "content": response.content}]
                continue
            break
        text = "".join(b.text for b in response.content if b.type == "text")
        plan = _extract_json(text)
        if not plan.get("search_terms"):
            raise ValueError("empty search_terms")
        plan["search_terms"] = [str(t) for t in plan["search_terms"]][:6]
        plan.setdefault("profile_summary", criteria.interests or "")
        return plan
    except Exception:
        log.exception("AI search plan failed; using fallback")
        return _fallback_plan(criteria)


def _fallback_plan(criteria: SearchCriteria) -> dict:
    """No-AI heuristic: use the interests text (or a generic term) directly."""
    terms: list[str] = []
    if criteria.interests:
        # take the first few comma/newline-separated phrases as search terms
        for chunk in re.split(r"[,\n;]+", criteria.interests):
            chunk = chunk.strip()
            if 2 <= len(chunk.split()) <= 6 or (chunk and len(terms) == 0):
                terms.append(chunk)
            if len(terms) >= 4:
                break
    if not terms and criteria.profile_text:
        terms.append(criteria.profile_text.strip().splitlines()[0][:60])
    if not terms:
        terms = ["software engineer"]  # last-resort generic term
    summary = (criteria.interests or "")[:500]
    return {"search_terms": terms, "profile_summary": summary}


def discover_company_jobs(criteria: SearchCriteria, plan: dict,
                          max_companies: int = 14) -> list[Job]:
    """Agentic company discovery — the priority channel of this app: web-search
    for companies the user would find interesting (near their location when
    given), fetch careers pages, and extract multiple live postings per
    company. Returns [] when AI is unavailable or nothing found.
    """
    interest_signal = criteria.interests or criteria.profile_text or plan.get("profile_summary")
    if not (criteria.use_ai and ai_available() and interest_signal):
        return []

    client = _get_client()
    location_clause = (
        f"Prefer companies with offices within ~{criteria.radius_miles} miles of "
        f"{criteria.location}, or fully remote roles."
        if criteria.location else
        "Location is unconstrained; remote-friendly companies are great."
    )
    prompt = f"""Find real, currently-open job postings directly on company career
sites — companies you discover yourself, NOT job boards. This is the most
important part of the search, so be thorough and aim for breadth.

Candidate:
{plan.get('profile_summary') or _criteria_summary(criteria)}

Their stated interests: {criteria.interests or interest_signal}

{location_clause}

Process:
1. Use web search to identify {max_companies} or more companies that strongly
   match the interests above — favor startups, labs, scale-ups, and niche
   firms over famous names, and include a mix of sizes.
2. For each promising company, fetch its careers/jobs page (or its ATS page on
   greenhouse.io, lever.co, ashbyhq.com, workable.com, etc.) and pull EVERY
   open role that fits the candidate — up to ~4 roles per company, not just one.
3. Strongly prefer the direct application URL on the company's own site or ATS
   (these are what the auto-apply feature fills); fall back to the careers-page
   URL only if no direct link exists.
4. Only include postings you actually verified exist (you fetched or saw the
   posting). Aim for at least 15-25 postings total when the field allows it.

Respond with ONLY a JSON array (possibly empty). Each element:
{{"company": "...", "title": "...", "location": "..." or null,
  "salary_text": "..." or null, "url": "https://...",
  "why_interesting": "one sentence"}}"""

    try:
        messages = [{"role": "user", "content": prompt}]
        tools = [
            {"type": "web_search_20260209", "name": "web_search", "max_uses": 25},
            {"type": "web_fetch_20260209", "name": "web_fetch", "max_uses": 25},
        ]
        for _ in range(14):
            response = _create(client,
                model=SMART_MODEL,
                max_tokens=32000,
                thinking={"type": "adaptive"},
                tools=tools,
                messages=messages,
            )
            if response.stop_reason == "pause_turn":
                messages = [messages[0], {"role": "assistant", "content": response.content}]
                continue
            break
        text = "".join(b.text for b in response.content if b.type == "text")
        raw = _extract_json(text)
        jobs: list[Job] = []
        for item in raw if isinstance(raw, list) else []:
            if not item.get("url") or not item.get("title") or not item.get("company"):
                continue
            jobs.append(Job(
                title=str(item["title"])[:200],
                company=str(item["company"])[:120],
                location=item.get("location"),
                salary_text=item.get("salary_text"),
                url=str(item["url"]),
                source="company_site",
                score_reason=item.get("why_interesting"),
            ))
        return jobs
    except Exception:
        log.exception("company discovery failed")
        return []


def answer_application_question(question: str, options: list[str] | None,
                                profile, job: dict) -> str | None:
    """Answer one application-form question on the user's behalf.

    For selects, returns one of `options` verbatim (or None). For free-text,
    returns a short first-person answer. Never invents facts not present in
    the profile — returns None when it can't answer truthfully.
    """
    if not ai_available():
        return None
    client = _get_client()
    profile_facts = (
        f"Name: {profile.first_name} {profile.last_name}. "
        f"Location: {profile.location or 'n/a'}. "
        f"Current company: {profile.current_company or 'n/a'}. "
        f"LinkedIn: {profile.linkedin_url or 'n/a'}. "
        f"Website: {profile.website or 'n/a'}. "
        f"Authorized to work: {'yes' if profile.work_authorized else 'no'}. "
        f"Needs visa sponsorship: {'yes' if profile.needs_sponsorship else 'no'}. "
        f"Additional notes: {profile.notes or 'none'}"
    )
    resume_text = getattr(profile, "resume_text", "")
    if resume_text:
        profile_facts += f"\n\nResume:\n{resume_text[:4000]}"
    if options:
        task = (f"Pick the single best option for this candidate. Respond with "
                f"ONLY the option text, verbatim. If none can be chosen truthfully, "
                f"respond with exactly SKIP.\nOptions:\n"
                + "\n".join(f"- {o}" for o in options))
    else:
        task = ("Write the answer the candidate would give, in first person, "
                "1-3 sentences, no preamble. If the question can't be answered "
                "truthfully from the facts above, respond with exactly SKIP.")
    prompt = f"""You are filling a job application for a candidate.

Candidate facts: {profile_facts}
Job: {job.get('title')} at {job.get('company')}

Application question: "{question}"

{task}"""
    try:
        response = _create(client,
            model=FAST_MODEL,
            max_tokens=1000,
            messages=[{"role": "user", "content": prompt}],
        )
        text = "".join(b.text for b in response.content if b.type == "text").strip()
        if not text or text.upper() == "SKIP":
            return None
        if options:
            # must match an option exactly (case-insensitive fallback)
            if text in options:
                return text
            for o in options:
                if o.strip().lower() == text.strip().lower():
                    return o
            return None
        return text[:1000]
    except Exception:
        log.exception("question answering failed")
        return None


def generate_cover_letter(profile, job: dict,
                          search_params: dict | None = None) -> str | None:
    """Write a short cover letter tailored to one posting, grounded strictly
    in the candidate facts we actually have (profile + the search's pasted
    resume/interests). Returns None when AI is unavailable or generation fails.
    """
    if not ai_available():
        return None
    client = _get_client()
    sp = search_params or {}

    background = []
    resume_text = getattr(profile, "resume_text", "") or sp.get("profile_text")
    if resume_text:
        background.append(f"Resume / profile text:\n{resume_text[:5000]}")
    if sp.get("interests"):
        background.append(f"Stated interests: {sp['interests']}")
    if profile.current_company:
        background.append(f"Current company: {profile.current_company}")
    if profile.location:
        background.append(f"Location: {profile.location}")
    if profile.notes:
        background.append(f"Notes: {profile.notes}")

    name = f"{profile.first_name} {profile.last_name}".strip() or "the candidate"
    description = (job.get("description") or "")[:1200]

    prompt = f"""Write a cover letter for this job application.

Candidate: {name}
{chr(10).join(background) or 'No background details provided — keep the letter genuine and modest.'}

Job: {job.get('title')} at {job.get('company')}
{f'Posting excerpt: {description}' if description else ''}

Rules:
- 150-220 words, first person, specific to this company and role.
- Ground every claim in the candidate facts above — NEVER invent employers,
  job titles, degrees, years of experience, or technologies not mentioned.
- Confident, warm, direct. No clichés ("I am writing to express my interest"),
  no placeholder brackets, no address or date header.
- Start with "Dear {job.get('company')} team," and end with the candidate's name.

Return ONLY the letter text."""
    try:
        response = _create(client,
            model=SMART_MODEL,
            max_tokens=2000,
            thinking={"type": "adaptive"},
            messages=[{"role": "user", "content": prompt}],
        )
        text = "".join(b.text for b in response.content if b.type == "text").strip()
        return text or None
    except Exception:
        log.exception("cover letter generation failed")
        return None


def score_jobs(jobs: list[dict], criteria: SearchCriteria, plan: dict,
               batch_size: int = 40) -> dict[int, tuple[int, str]]:
    """Relevance-score jobs against the candidate. Returns {job_id: (score, reason)}."""
    if not (criteria.use_ai and ai_available()) or not jobs:
        return {}

    client = _get_client()
    results: dict[int, tuple[int, str]] = {}
    candidate = plan.get("profile_summary") or _criteria_summary(criteria)

    for i in range(0, len(jobs), batch_size):
        batch = jobs[i:i + batch_size]
        listing = "\n".join(
            f"- id={j['id']}: {j['title']} @ {j['company']}"
            f" ({j.get('location') or 'location n/a'})"
            f"{' | ' + (j.get('description') or '')[:200] if j.get('description') else ''}"
            for j in batch
        )
        prompt = f"""Score each job 0-100 for how well it fits this candidate.

Candidate: {candidate}
Stated interests: {criteria.interests or 'not specified'}
Constraints: arrangements={criteria.arrangements or 'any'}, \
types={criteria.employment_types or 'any'}, \
salary={criteria.salary_min or 'any'}-{criteria.salary_max or 'any'}

Jobs:
{listing}

Scoring: 80+ = strong fit and likely interesting; 50-79 = plausible fit;
<50 = weak fit. Respond with ONLY a JSON array:
[{{"id": 123, "score": 87, "reason": "short phrase"}}, ...]
Include every job exactly once."""
        try:
            response = _create(client,
                model=FAST_MODEL,
                max_tokens=16000,
                thinking={"type": "adaptive"},
                messages=[{"role": "user", "content": prompt}],
            )
            text = "".join(b.text for b in response.content if b.type == "text")
            for item in _extract_json(text):
                jid = int(item["id"])
                score = max(0, min(100, int(item["score"])))
                results[jid] = (score, str(item.get("reason", ""))[:300])
        except Exception as exc:
            if "credit balance" in str(exc).lower():
                log.error("API credits exhausted — aborting scoring")
                break  # no point burning the remaining batches
            log.exception("scoring batch failed; continuing")
    return results
