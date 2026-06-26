"""Auto-apply engine.

One click in the UI calls apply_to_job(), which runs in its own thread:

  1. Opens a visible Chromium window (Playwright) on the posting URL.
  2. If the posting is on a job board, follows the "apply" link out to the
     company's ATS (Greenhouse, Lever, Ashby, Workable, SmartRecruiters, …).
  3. Finds the application form (including inside iframes) and fills it from
     the saved ApplicationProfile: name, email, phone, links, location, and
     the resume file. Unmapped required questions are answered by Claude when
     an API key is configured.
  4. By default it STOPS there — the browser stays open so the user reviews
     and clicks submit themselves (job status: 'applying'). With
     profile.auto_submit enabled it presses submit and marks 'applied'.

LinkedIn Easy Apply and Indeed Apply sit behind logins, so for those the
window is opened for manual completion and the job is marked accordingly.
"""
from __future__ import annotations

import logging
import os
import re
import threading

from . import ai, database
from .models import ApplicationProfile

log = logging.getLogger("jobapplier.apply")

# ATS hosts we know how to reach a form on
ATS_HOSTS = (
    "greenhouse.io", "lever.co", "ashbyhq.com", "workable.com",
    "smartrecruiters.com", "jobvite.com", "bamboohr.com", "icims.com",
    "myworkdayjobs.com", "recruitee.com", "breezy.hr", "applytojob.com",
)

RESUME_RE = re.compile(r"resume|\bcv\b|curriculum", re.I)
COVER_RE = re.compile(
    r"cover\s*letter|why.{0,40}(this\s+company|this\s+role|join|interested|apply|us\b)"
    r"|motivat|anything\s+else.{0,30}know", re.I)

# label keywords -> profile attribute
FIELD_MAP: list[tuple[re.Pattern, str]] = [
    (re.compile(r"first\s*name|given\s*name", re.I), "first_name"),
    (re.compile(r"last\s*name|family\s*name|surname", re.I), "last_name"),
    (re.compile(r"full\s*name|^name$|your\s*name", re.I), "_full_name"),
    (re.compile(r"e[-\s]?mail", re.I), "email"),
    (re.compile(r"phone|mobile|tel", re.I), "phone"),
    (re.compile(r"linked\s*in", re.I), "linkedin_url"),
    (re.compile(r"website|portfolio|github|personal\s*site|url", re.I), "website"),
    (re.compile(r"location|city|where.*based|address", re.I), "location"),
    (re.compile(r"current\s*(company|employer)|organization", re.I), "current_company"),
]

_MAX_AI_ANSWERS = 8


def start_apply(job_id: int) -> None:
    threading.Thread(target=apply_to_job, args=(job_id,), daemon=True).start()


def apply_to_job(job_id: int, unattended: bool = False) -> None:
    """Fill one application.

    unattended=True (bulk mode with auto-submit): never leave a window open
    waiting for the user — anything that can't be completed end-to-end is
    marked failed/skipped with a note and the browser closes so the queue
    can move on.
    """
    job = database.get_job(job_id)
    if job is None:
        return
    profile = database.get_profile()
    if not profile.complete():
        database.set_job_status(job_id, "failed",
                                "Fill in your application profile first (name + email).")
        return

    database.set_job_status(job_id, "applying", "Opening posting…")
    headless = bool(os.environ.get("JOBAPPLIER_HEADLESS"))  # tests only

    # Lazily generate (and persist) the tailored cover letter — only when the
    # form actually has a cover-letter field.
    def get_cover_letter() -> str | None:
        if "text" not in _letter_cache:
            text = job.get("cover_letter")
            if not text and profile.include_cover_letters and ai.ai_available():
                database.set_apply_note(job_id, "Writing tailored cover letter…")
                search = database.get_search(job["search_id"]) if job.get("search_id") else None
                text = ai.generate_cover_letter(profile, job, (search or {}).get("params"))
                if text:
                    database.set_cover_letter(job_id, text)
            _letter_cache["text"] = text
        return _letter_cache["text"]
    _letter_cache: dict = {}

    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=headless)
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            page.goto(job["url"], wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(2500)  # let client-side apps render

            host = _host(page.url)

            # Job boards behind logins: hand over to the user unless the
            # posting links out to a company ATS we can fill.
            board = ("LinkedIn" if "linkedin.com" in host
                     else "Indeed" if "indeed.com" in host else None)
            if board and not _find_external_apply(page):
                if unattended:
                    database.set_job_status(
                        job_id, "skipped",
                        f"{board} requires sign-in — apply manually.")
                    browser.close()
                    return
                database.set_job_status(
                    job_id, "applying",
                    f"{board} requires sign-in — window opened, finish the "
                    "application manually, then mark as applied.")
                _wait_for_close(page, browser)
                return

            # Follow an external apply link if we're not on an ATS yet
            if not _is_ats(page.url):
                link = _find_external_apply(page)
                if link:
                    database.set_apply_note(job_id, "Following apply link to company site…")
                    page.goto(link, wait_until="domcontentloaded", timeout=45000)
                    page.wait_for_timeout(2500)

            # Some ATSes hide the form behind an "Apply" button on the page
            _click_apply_button(page)

            database.set_apply_note(job_id, "Filling application form…")
            filled, skipped = _fill_form(page, profile, job, get_cover_letter)

            if filled == 0:
                if unattended:
                    database.set_job_status(
                        job_id, "failed",
                        "No auto-fillable form found — apply manually.")
                    browser.close()
                    return
                database.set_job_status(
                    job_id, "applying",
                    "No auto-fillable form found — window opened for manual "
                    "completion. Mark as applied when done.")
                _wait_for_close(page, browser)
                return

            summary = f"Filled {filled} field{'s' if filled != 1 else ''}"
            if skipped:
                summary += f" ({len(skipped)} need attention: {', '.join(skipped[:4])})"

            if profile.auto_submit and not skipped:
                if _submit(page):
                    database.set_job_status(job_id, "applied", summary + " — submitted.")
                    page.wait_for_timeout(3000)
                    browser.close()
                    return
                summary += " — couldn't find submit button"

            if unattended:
                database.set_job_status(
                    job_id, "failed",
                    summary + ". Needs manual review — click Retry to open it attended.")
                browser.close()
                return

            database.set_job_status(
                job_id, "applying",
                summary + ". Review in the browser window, submit, then mark as applied.")
            _wait_for_close(page, browser)

    except Exception as exc:
        log.exception("auto-apply failed for job %s", job_id)
        msg = str(exc)
        if "Executable doesn't exist" in msg or "playwright install" in msg:
            note = ("Browser not installed. Run once in the project folder: "
                    "venv\\Scripts\\python.exe -m playwright install chromium")
        else:
            note = f"Auto-apply error: {msg.splitlines()[0][:200]}"
        database.set_job_status(job_id, "failed", note)


# --- bulk apply ----------------------------------------------------------------

_bulk_lock = threading.Lock()
_bulk = {"active": False, "stop": False, "total": 0, "done": 0, "current": None}


def start_bulk(job_ids: list[int]) -> int:
    """Queue jobs and ensure the worker is running. Returns count queued."""
    queued = database.queue_jobs(job_ids)
    with _bulk_lock:
        _bulk["total"] += queued
        if queued and not _bulk["active"]:
            _bulk["active"] = True
            _bulk["stop"] = False
            threading.Thread(target=_bulk_worker, daemon=True).start()
    return queued


def stop_bulk() -> int:
    """Finish the current job, then stop; remaining queued jobs revert to found."""
    with _bulk_lock:
        _bulk["stop"] = True
    return database.requeue_queued_to_found()


def bulk_status() -> dict:
    with _bulk_lock:
        return {k: _bulk[k] for k in ("active", "total", "done", "current")}


def _bulk_worker() -> None:
    """Process the queue one job at a time, best fit first.

    With auto-submit ON each application runs unattended (problems are flagged
    and skipped past). With auto-submit OFF this is a review conveyor: each
    pre-filled window blocks the queue until the user closes it.
    """
    try:
        while True:
            with _bulk_lock:
                if _bulk["stop"]:
                    break
            job = database.next_queued_job()
            if job is None:
                break
            with _bulk_lock:
                _bulk["current"] = {"id": job["id"], "title": job["title"],
                                    "company": job["company"]}
            profile = database.get_profile()  # fresh — user may flip auto_submit mid-run
            apply_to_job(job["id"], unattended=profile.auto_submit)
            with _bulk_lock:
                _bulk["done"] += 1
                _bulk["current"] = None
    except Exception:
        log.exception("bulk worker crashed")
    finally:
        database.requeue_queued_to_found()  # never strand rows in 'queued'
        with _bulk_lock:
            _bulk.update(active=False, stop=False, total=0, done=0, current=None)


# --- navigation helpers ------------------------------------------------------

def _host(url: str) -> str:
    m = re.match(r"https?://([^/]+)", url or "")
    return m.group(1).lower() if m else ""


def _is_ats(url: str) -> bool:
    return any(h in url for h in ATS_HOSTS)


def _find_external_apply(page) -> str | None:
    """Look for an anchor that leads off-board to a known ATS."""
    try:
        for a in page.query_selector_all("a[href]")[:400]:
            href = a.get_attribute("href") or ""
            if _is_ats(href):
                return href
    except Exception:
        pass
    return None


def _click_apply_button(page) -> None:
    """Greenhouse/Workday-style pages need an 'Apply' click to reveal the form."""
    if page.query_selector("input[type=file]"):
        return  # form already visible
    for sel in ("a:has-text('Apply')", "button:has-text('Apply')"):
        try:
            el = page.query_selector(sel)
            if el and el.is_visible():
                el.click(timeout=5000)
                page.wait_for_timeout(2000)
                return
        except Exception:
            continue


def _wait_for_close(page, browser, max_minutes: int = 30) -> None:
    """Keep the thread (and therefore the browser window) alive until the user
    closes it or the timeout passes."""
    try:
        page.wait_for_event("close", timeout=max_minutes * 60_000)
    except Exception:
        pass
    finally:
        try:
            browser.close()
        except Exception:
            pass


# --- form filling -------------------------------------------------------------

def _fill_form(page, profile: ApplicationProfile, job: dict,
               get_cover_letter=None) -> tuple[int, list[str]]:
    """Fill the most form-dense frame on the page. Returns (filled_count,
    labels of required fields we could not handle)."""
    frames = [page.main_frame] + [f for f in page.frames if f != page.main_frame]
    best = max(frames, key=_form_weight, default=page.main_frame)
    return _fill_frame(best, profile, job, get_cover_letter)


def _form_weight(frame) -> int:
    try:
        return frame.evaluate(
            "document.querySelectorAll('input,textarea,select').length")
    except Exception:
        return 0


def _label_for(frame, el) -> str:
    """Best-effort human label for a form control."""
    for attr in ("aria-label", "placeholder", "name", "id"):
        v = el.get_attribute(attr)
        if v and len(v) > 1:
            label = v
            break
    else:
        label = ""
    try:
        eid = el.get_attribute("id")
        if eid:
            lab = frame.query_selector(f'label[for="{css_escape(eid)}"]')
            if lab:
                t = (lab.inner_text() or "").strip()
                if t:
                    return t
        t = el.evaluate(
            "e => e.closest('label') ? e.closest('label').innerText : ''") or ""
        if t.strip():
            return t.strip()
    except Exception:
        pass
    return label


def css_escape(s: str) -> str:
    return re.sub(r'(["\\\\])', r"\\\1", s)


def _value_for(label: str, profile: ApplicationProfile) -> str | None:
    for pattern, attr in FIELD_MAP:
        if pattern.search(label):
            if attr == "_full_name":
                return f"{profile.first_name} {profile.last_name}".strip()
            return getattr(profile, attr) or None
    return None


def _fill_frame(frame, profile: ApplicationProfile, job: dict,
                get_cover_letter=None) -> tuple[int, list[str]]:
    filled = 0
    needs_attention: list[str] = []
    ai_budget = _MAX_AI_ANSWERS

    # Resume upload first — it often triggers autofill-from-resume features.
    # With several file inputs (e.g. resume + cover letter), pick by label.
    try:
        if profile.resume_path and os.path.exists(profile.resume_path):
            file_inputs = frame.query_selector_all("input[type=file]")
            target = None
            if len(file_inputs) == 1:
                target = file_inputs[0]
            else:
                for f in file_inputs:
                    if RESUME_RE.search(_label_for(frame, f) or ""):
                        target = f
                        break
            if target:
                target.set_input_files(profile.resume_path)
                filled += 1
                frame.wait_for_timeout(1500)
    except Exception:
        pass

    # text-ish inputs
    for el in frame.query_selector_all(
            "input[type=text], input[type=email], input[type=tel], "
            "input[type=url], input:not([type]), textarea"):
        try:
            if not el.is_visible() or el.input_value():
                continue
            label = _label_for(frame, el)
            value = _value_for(label, profile)
            is_textarea = el.evaluate("e => e.tagName") == "TEXTAREA"
            required = bool(el.get_attribute("required") or
                            el.get_attribute("aria-required") == "true")

            if value:
                el.fill(value)
                filled += 1
            elif is_textarea and COVER_RE.search(label):
                letter = get_cover_letter() if get_cover_letter else None
                if letter:
                    el.fill(letter)
                    filled += 1
                elif required:
                    needs_attention.append(label[:50])
            elif required and is_textarea and ai_budget > 0 and ai.ai_available():
                answer = ai.answer_application_question(label, None, profile, job)
                ai_budget -= 1
                if answer:
                    el.fill(answer)
                    filled += 1
                else:
                    needs_attention.append(label[:50])
            elif required:
                needs_attention.append(label[:50])
        except Exception:
            continue

    # selects (work authorization, sponsorship, how-did-you-hear, …)
    for el in frame.query_selector_all("select"):
        try:
            if not el.is_visible() or el.input_value():
                continue
            label = _label_for(frame, el)
            options = el.evaluate(
                "e => [...e.options].map(o => o.label || o.value).filter(Boolean)")
            choice = _select_choice(label, options, profile)
            if choice is None and ai_budget > 0 and ai.ai_available():
                choice = ai.answer_application_question(label, options, profile, job)
                ai_budget -= 1
            if choice:
                el.select_option(label=choice)
                filled += 1
            elif el.get_attribute("required"):
                needs_attention.append(label[:50])
        except Exception:
            continue

    return filled, needs_attention


def _select_choice(label: str, options: list[str],
                   profile: ApplicationProfile) -> str | None:
    """Deterministic answers for the two ubiquitous compliance questions."""
    def pick(want_yes: bool) -> str | None:
        for o in options:
            if re.fullmatch(r"\s*yes\s*", o, re.I) and want_yes:
                return o
            if re.fullmatch(r"\s*no\s*", o, re.I) and not want_yes:
                return o
        return None

    if re.search(r"authoriz|legally\s+(able|allowed)\s+to\s+work|right\s+to\s+work",
                 label, re.I):
        return pick(profile.work_authorized)
    if re.search(r"sponsor", label, re.I):
        return pick(profile.needs_sponsorship)
    return None


def _submit(page) -> bool:
    for sel in ("button[type=submit]", "input[type=submit]",
                "button:has-text('Submit application')",
                "button:has-text('Submit')"):
        try:
            el = page.query_selector(sel)
            if el and el.is_visible():
                el.click(timeout=5000)
                return True
        except Exception:
            continue
    return False
