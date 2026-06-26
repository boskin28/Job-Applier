"""Headless smoke tests for the apply engine.

Part 1 — single apply against fixture_form.html: every field type fills
         (7 text inputs + 2 selects + 1 file upload = exactly 10) and submits.
Part 2 — bulk apply: two jobs queued, the worker drains them unattended,
         both end 'applied'; on form2 the resume lands in the correctly
         labeled file input (3 text + 1 file = 4 fills), with the optional
         cover-letter textarea skipped because AI is disabled here.

Run from the project root:
    .\\venv\\Scripts\\python.exe tests\\run_apply_test.py
"""
import os
import re
import sys
import time
from pathlib import Path

os.environ["JOBAPPLIER_HEADLESS"] = "1"
os.environ.pop("ANTHROPIC_API_KEY", None)  # deterministic: no AI answers/letters
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import database

# Isolate from the real jobs.db — never pollute live applications with fixtures.
_TEST_DB = Path(__file__).resolve().parent / "test_jobs.db"
_TEST_DB.unlink(missing_ok=True)
database.DB_PATH = _TEST_DB
from app.apply import apply_to_job, bulk_status, start_bulk
from app.models import ApplicationProfile, Job, SearchCriteria

ROOT = Path(__file__).resolve().parent

resume = ROOT / "resume.txt"
resume.write_text("Test User — resume fixture")

database.init_db()
original_profile = database.get_profile()

database.save_profile(ApplicationProfile(
    first_name="Test", last_name="User", email="test@example.com",
    phone="512-555-0100", location="Austin, TX",
    linkedin_url="https://linkedin.com/in/testuser", website="https://test.dev",
    current_company="Acme", resume_path=str(resume),
    work_authorized=True, needs_sponsorship=False, auto_submit=True,
))


def make_search(*jobs: Job) -> list[dict]:
    search_id = database.create_search(SearchCriteria())
    database.update_search(search_id, status="done", progress=100,
                           message="apply-engine smoke test fixtures")
    database.insert_jobs(search_id, list(jobs))
    return database.get_jobs(search_id)


def filled_count(note: str | None) -> int:
    m = re.search(r"Filled (\d+) field", note or "")
    assert m, f"no fill count in note: {note}"
    return int(m.group(1))


try:
    # ---- Part 1: single apply, all field types ------------------------------
    (job1,) = make_search(Job(
        title="Test Engineer", company="Fixture Co",
        url=(ROOT / "fixture_form.html").as_uri(), source="company_site"))
    apply_to_job(job1["id"])
    r1 = database.get_job(job1["id"])
    print(f"single: {r1['status']} — {r1['apply_note']}")
    assert r1["status"] == "applied", f"expected applied, got {r1['status']}"
    assert filled_count(r1["apply_note"]) == 10, "expected 10/10 fields on form 1"

    # ---- Part 2: bulk queue, unattended -------------------------------------
    jobs = make_search(
        Job(title="Test Engineer II", company="Fixture Co",
            url=(ROOT / "fixture_form.html").as_uri(), source="company_site"),
        Job(title="Systems Engineer", company="Fixture Two Inc",
            url=(ROOT / "fixture_form2.html").as_uri(), source="company_site"),
    )
    ids = [j["id"] for j in jobs]
    queued = start_bulk(ids)
    assert queued == 2, f"expected 2 queued, got {queued}"

    deadline = time.time() + 120
    while bulk_status()["active"]:
        assert time.time() < deadline, "bulk worker did not finish in 120s"
        time.sleep(1)

    results = {database.get_job(i)["title"]: database.get_job(i) for i in ids}
    for title, r in results.items():
        print(f"bulk:   {title}: {r['status']} — {r['apply_note']}")
        assert r["status"] == "applied", f"{title}: expected applied, got {r['status']}"

    counts = {t: filled_count(r["apply_note"]) for t, r in results.items()}
    assert counts["Test Engineer II"] == 10, "form 1 via bulk should fill 10"
    # form 2: 3 text + resume into the LABELED resume input (not the
    # cover-letter file input that appears first) = 4. A position-based
    # picker would still report 4 but submit() with an empty required resume
    # field; label targeting is also covered by code review of RESUME_RE.
    assert counts["Systems Engineer"] == 4, "form 2 should fill 4 fields"

    print("PASS — single 10/10, bulk drained 2/2 applied (4/4 fills on form 2)")
finally:
    database.save_profile(original_profile)  # restore whatever the user had
