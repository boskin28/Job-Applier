"""FastAPI app: JSON API + static single-page UI."""
from __future__ import annotations

import logging
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()  # picks up ANTHROPIC_API_KEY from .env before app modules read it

import csv
import io

from fastapi import FastAPI, HTTPException, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from . import ai, apply as apply_engine, auth, database, pipeline, resume as resume_lib
from .models import ApplicationProfile, SearchCriteria

RESUME_EXTS = {".pdf", ".docx", ".txt"}

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(name)s %(levelname)s %(message)s")

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"

app = FastAPI(title="Job Applier")
auth.setup_auth(app)  # site-wide password protection (login page + session cookie)
database.init_db()


@app.get("/api/config")
def get_config():
    return {"ai_available": ai.ai_available()}


@app.post("/api/search")
def create_search(criteria: SearchCriteria):
    search_id = database.create_search(criteria)
    pipeline.start_search(search_id, criteria)
    return {"search_id": search_id}


@app.get("/api/search/{search_id}")
def search_status(search_id: int):
    s = database.get_search(search_id)
    if s is None:
        raise HTTPException(404, "search not found")
    return {
        "id": s["id"], "status": s["status"], "progress": s["progress"],
        "message": s["message"], "job_count": s["job_count"],
    }


@app.get("/api/search/{search_id}/jobs")
def search_jobs(search_id: int):
    if database.get_search(search_id) is None:
        raise HTTPException(404, "search not found")
    return database.get_jobs(search_id)


@app.get("/api/jobs/{job_id}")
def get_job(job_id: int):
    job = database.get_job(job_id)
    if job is None:
        raise HTTPException(404, "job not found")
    return job


@app.post("/api/jobs/{job_id}/status")
def set_status(job_id: int, payload: dict):
    """Manual pipeline transitions from the UI (mark applied / skip / reset)."""
    status = payload.get("status")
    if status not in {"found", "queued", "applying", "applied", "failed", "skipped"}:
        raise HTTPException(400, "invalid status")
    database.set_job_status(job_id, status, payload.get("note"))
    return {"ok": True}


@app.delete("/api/jobs/{job_id}")
def delete_job(job_id: int):
    """Permanently remove a job/application record (used by the tracker's
    delete button)."""
    if database.get_job(job_id) is None:
        raise HTTPException(404, "job not found")
    database.delete_job(job_id)
    return {"ok": True}


@app.post("/api/jobs/{job_id}/apply")
def auto_apply(job_id: int):
    """One-click auto-apply: opens a browser, navigates to the posting, and
    fills the application form from the saved profile."""
    job = database.get_job(job_id)
    if job is None:
        raise HTTPException(404, "job not found")
    if job["status"] == "applying":
        raise HTTPException(409, "application already in progress")
    if not database.get_profile().complete():
        raise HTTPException(400, "complete your application profile first")
    apply_engine.start_apply(job_id)
    return {"ok": True}


@app.get("/api/applications")
def list_applications():
    """All jobs acted on across every search (the application tracker)."""
    return {
        "applications": database.get_applications(),
        "counts": database.application_counts(),
    }


@app.get("/api/applications/count")
def applications_count():
    """Lightweight counts for the nav badge."""
    return database.application_counts()


@app.get("/api/applications/export.csv")
def export_applications():
    """Download the tracker as a spreadsheet."""
    apps = database.get_applications()
    buf = io.StringIO()
    fields = ["status", "applied_at", "title", "company", "location",
              "salary_text", "score", "source", "url"]
    writer = csv.DictWriter(buf, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    for app_row in apps:
        writer.writerow({k: app_row.get(k, "") for k in fields})
    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=applications.csv"},
    )


@app.post("/api/bulk-apply")
def bulk_apply(payload: dict):
    """Queue many jobs for the sequential apply worker (best fit first)."""
    try:
        ids = [int(i) for i in (payload.get("job_ids") or [])]
    except (TypeError, ValueError):
        raise HTTPException(400, "job_ids must be a list of ids")
    if not ids:
        raise HTTPException(400, "no job ids given")
    if not database.get_profile().complete():
        raise HTTPException(400, "complete your application profile first")
    queued = apply_engine.start_bulk(ids)
    return {"queued": queued}


@app.post("/api/bulk-apply/stop")
def bulk_apply_stop():
    """Finish the in-flight application, return the rest of the queue to found."""
    return {"reverted": apply_engine.stop_bulk()}


@app.get("/api/bulk-apply/status")
def bulk_apply_status():
    return apply_engine.bulk_status()


@app.post("/api/jobs/{job_id}/cover-letter")
def cover_letter(job_id: int, payload: dict | None = None):
    """Return the job's tailored cover letter, generating it on first request
    (or when force=true)."""
    job = database.get_job(job_id)
    if job is None:
        raise HTTPException(404, "job not found")
    force = bool((payload or {}).get("force"))
    if job.get("cover_letter") and not force:
        return {"cover_letter": job["cover_letter"]}
    if not ai.ai_available():
        raise HTTPException(400, "cover letters require an ANTHROPIC_API_KEY")
    search = database.get_search(job["search_id"]) if job.get("search_id") else None
    letter = ai.generate_cover_letter(
        database.get_profile(), job, (search or {}).get("params"))
    if not letter:
        raise HTTPException(502, "letter generation failed — see server log")
    database.set_cover_letter(job_id, letter)
    return {"cover_letter": letter}


@app.get("/api/profile")
def get_profile():
    p = database.get_profile()
    data = p.model_dump()
    data.pop("resume_text", None)  # can be large; the UI only needs a summary
    data["complete"] = p.complete()
    data["resume_name"] = Path(p.resume_path).name if p.resume_path else None
    data["resume_words"] = len(p.resume_text.split()) if p.resume_text else 0
    return data


@app.post("/api/profile")
def save_profile(profile: ApplicationProfile):
    # preserve the stored resume — the UI form doesn't send these back
    existing = database.get_profile()
    if not profile.resume_path:
        profile.resume_path = existing.resume_path
    if not profile.resume_text:
        profile.resume_text = existing.resume_text
    database.save_profile(profile)
    return {"ok": True, "complete": profile.complete()}


@app.post("/api/profile/resume")
async def upload_resume(file: UploadFile):
    """Upload a resume (PDF/DOCX/TXT). Extracts the text — used both to inform
    the AI search and to fill application forms — and rejects files with no
    readable text (e.g. scanned-image PDFs)."""
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in RESUME_EXTS:
        raise HTTPException(400, "Resume must be a PDF, DOCX, or TXT file.")
    raw = await file.read()
    try:
        text = resume_lib.extract_text(raw, suffix)
    except resume_lib.NoReadableText as exc:
        raise HTTPException(422, str(exc))

    dest_dir = Path(__file__).resolve().parent.parent / "data"
    dest_dir.mkdir(exist_ok=True)
    dest = dest_dir / f"resume{suffix}"
    dest.write_bytes(raw)
    profile = database.get_profile()
    profile.resume_path = str(dest)
    profile.resume_text = text
    database.save_profile(profile)
    return {"ok": True, "resume_name": dest.name, "words": len(text.split())}


@app.get("/")
def index():
    return FileResponse(STATIC_DIR / "index.html")


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
