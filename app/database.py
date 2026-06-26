"""SQLite persistence. One file, no ORM.

The jobs table carries a `status` column modelling the application pipeline
(found -> queued -> applying -> applied / failed / skipped) so the future
auto-apply worker can claim rows without schema changes.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path

from .models import ApplicationProfile, Job, SearchCriteria

DB_PATH = Path(__file__).resolve().parent.parent / "jobs.db"
_lock = threading.Lock()


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with _connect() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS searches (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT DEFAULT (datetime('now')),
                status TEXT DEFAULT 'pending',
                progress INTEGER DEFAULT 0,
                message TEXT DEFAULT '',
                params_json TEXT
            );

            CREATE TABLE IF NOT EXISTS jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                search_id INTEGER REFERENCES searches(id),
                title TEXT NOT NULL,
                company TEXT NOT NULL,
                location TEXT,
                salary_min REAL,
                salary_max REAL,
                salary_text TEXT,
                job_type TEXT,
                remote TEXT,
                url TEXT NOT NULL,
                source TEXT,
                score INTEGER,
                score_reason TEXT,
                description TEXT,
                status TEXT DEFAULT 'found',
                created_at TEXT DEFAULT (datetime('now')),
                UNIQUE(search_id, url)
            );

            CREATE TABLE IF NOT EXISTS profile (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                data_json TEXT
            );
            """
        )
        # migrations
        cols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)")}
        if "apply_note" not in cols:
            conn.execute("ALTER TABLE jobs ADD COLUMN apply_note TEXT")
        if "cover_letter" not in cols:
            conn.execute("ALTER TABLE jobs ADD COLUMN cover_letter TEXT")
        if "applied_at" not in cols:
            conn.execute("ALTER TABLE jobs ADD COLUMN applied_at TEXT")


def create_search(criteria: SearchCriteria) -> int:
    with _lock, _connect() as conn:
        cur = conn.execute(
            "INSERT INTO searches (params_json) VALUES (?)",
            (criteria.model_dump_json(),),
        )
        return cur.lastrowid


def update_search(search_id: int, *, status: str | None = None,
                  progress: int | None = None, message: str | None = None) -> None:
    sets, vals = [], []
    if status is not None:
        sets.append("status = ?"); vals.append(status)
    if progress is not None:
        sets.append("progress = ?"); vals.append(progress)
    if message is not None:
        sets.append("message = ?"); vals.append(message)
    if not sets:
        return
    vals.append(search_id)
    with _lock, _connect() as conn:
        conn.execute(f"UPDATE searches SET {', '.join(sets)} WHERE id = ?", vals)


def get_search(search_id: int) -> dict | None:
    with _connect() as conn:
        row = conn.execute("SELECT * FROM searches WHERE id = ?", (search_id,)).fetchone()
        if row is None:
            return None
        d = dict(row)
        d["params"] = json.loads(d.pop("params_json") or "{}")
        d["job_count"] = conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE search_id = ?", (search_id,)
        ).fetchone()[0]
        return d


def insert_jobs(search_id: int, jobs: list[Job]) -> int:
    """Insert jobs, silently skipping duplicates (same search + URL)."""
    inserted = 0
    with _lock, _connect() as conn:
        for j in jobs:
            try:
                conn.execute(
                    """INSERT INTO jobs (search_id, title, company, location,
                        salary_min, salary_max, salary_text, job_type, remote,
                        url, source, score, score_reason, description, status)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (search_id, j.title, j.company, j.location, j.salary_min,
                     j.salary_max, j.salary_text, j.job_type, j.remote, j.url,
                     j.source, j.score, j.score_reason, j.description, j.status),
                )
                inserted += 1
            except sqlite3.IntegrityError:
                pass  # duplicate URL within this search
    return inserted


_JOB_COLUMNS = """id, search_id, title, company, location, salary_min, salary_max,
                  salary_text, job_type, remote, url, source, score,
                  score_reason, status, apply_note, cover_letter, applied_at"""


def get_jobs(search_id: int) -> list[dict]:
    with _connect() as conn:
        rows = conn.execute(
            f"""SELECT {_JOB_COLUMNS}
               FROM jobs WHERE search_id = ?
               ORDER BY score IS NULL, score DESC, company""",
            (search_id,),
        ).fetchall()
        return [dict(r) for r in rows]


def get_job(job_id: int) -> dict | None:
    with _connect() as conn:
        row = conn.execute(
            f"SELECT {_JOB_COLUMNS} FROM jobs WHERE id = ?", (job_id,)
        ).fetchone()
        return dict(row) if row else None


def update_job_scores(scores: dict[int, tuple[int, str]]) -> None:
    """scores: {job_id: (score, reason)}"""
    with _lock, _connect() as conn:
        for job_id, (score, reason) in scores.items():
            conn.execute(
                "UPDATE jobs SET score = ?, score_reason = ? WHERE id = ?",
                (score, reason, job_id),
            )


def set_job_status(job_id: int, status: str, note: str | None = None) -> None:
    # Stamp applied_at the first time a job reaches 'applied'; clear it if the
    # user moves the job back out of 'applied' (e.g. restore / re-queue).
    with _lock, _connect() as conn:
        sets = ["status = ?"]
        vals: list = [status]
        if note is not None:
            sets.append("apply_note = ?"); vals.append(note)
        if status == "applied":
            sets.append("applied_at = COALESCE(applied_at, datetime('now'))")
        elif status in ("found", "queued"):
            sets.append("applied_at = NULL")
        vals.append(job_id)
        conn.execute(f"UPDATE jobs SET {', '.join(sets)} WHERE id = ?", vals)


def set_apply_note(job_id: int, note: str) -> None:
    with _lock, _connect() as conn:
        conn.execute("UPDATE jobs SET apply_note = ? WHERE id = ?", (note, job_id))


def delete_job(job_id: int) -> None:
    with _lock, _connect() as conn:
        conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))


def set_cover_letter(job_id: int, text: str) -> None:
    with _lock, _connect() as conn:
        conn.execute("UPDATE jobs SET cover_letter = ? WHERE id = ?", (text, job_id))


# --- bulk-apply queue ---------------------------------------------------------

def queue_jobs(job_ids: list[int]) -> int:
    """Mark jobs as queued for the bulk worker. Only jobs that aren't already
    being processed are eligible. Returns the number actually queued."""
    queued = 0
    with _lock, _connect() as conn:
        for jid in job_ids:
            cur = conn.execute(
                "UPDATE jobs SET status = 'queued', apply_note = NULL "
                "WHERE id = ? AND status IN ('found', 'failed', 'skipped')",
                (jid,),
            )
            queued += cur.rowcount
    return queued


def next_queued_job() -> dict | None:
    """Best-scored queued job first."""
    with _connect() as conn:
        row = conn.execute(
            f"""SELECT {_JOB_COLUMNS} FROM jobs WHERE status = 'queued'
               ORDER BY score IS NULL, score DESC, id LIMIT 1"""
        ).fetchone()
        return dict(row) if row else None


def requeue_queued_to_found() -> int:
    """Cancel the remaining queue (bulk-apply stop)."""
    with _lock, _connect() as conn:
        return conn.execute(
            "UPDATE jobs SET status = 'found' WHERE status = 'queued'"
        ).rowcount


# --- applications tracker -----------------------------------------------------

# Pipeline ordering for dedupe: when the same posting (URL) appears in more than
# one search, keep the row that's furthest along.
_STATUS_RANK = {"applied": 5, "applying": 4, "queued": 3, "failed": 2, "skipped": 1}


def get_applications() -> list[dict]:
    """Every job across all searches that has left the 'found' state — the full
    application activity log. Deduplicated by posting URL (most-advanced status
    wins), newest activity first."""
    with _connect() as conn:
        rows = conn.execute(
            f"""SELECT {_JOB_COLUMNS}, created_at AS found_at
               FROM jobs
               WHERE status != 'found'
               ORDER BY COALESCE(applied_at, created_at) DESC"""
        ).fetchall()

    best: dict[str, dict] = {}
    for r in rows:
        d = dict(r)
        key = d["url"]
        cur = best.get(key)
        if cur is None or _STATUS_RANK.get(d["status"], 0) > _STATUS_RANK.get(cur["status"], 0):
            best[key] = d

    # Primary: status rank (applied first). Secondary: most recent activity.
    # Both descending, so a single reverse=True over the tuple does it.
    return sorted(best.values(), key=lambda d: (
        _STATUS_RANK.get(d["status"], 0),
        d.get("applied_at") or d.get("found_at") or "",
    ), reverse=True)


def application_counts() -> dict[str, int]:
    """Counts by status across all searches, deduplicated by URL."""
    counts: dict[str, int] = {}
    for app in get_applications():
        counts[app["status"]] = counts.get(app["status"], 0) + 1
    counts["total"] = sum(counts.values())
    return counts


def get_profile() -> ApplicationProfile:
    with _connect() as conn:
        row = conn.execute("SELECT data_json FROM profile WHERE id = 1").fetchone()
        if row is None:
            return ApplicationProfile()
        return ApplicationProfile.model_validate_json(row["data_json"])


def save_profile(profile: ApplicationProfile) -> None:
    with _lock, _connect() as conn:
        conn.execute(
            "INSERT INTO profile (id, data_json) VALUES (1, ?) "
            "ON CONFLICT(id) DO UPDATE SET data_json = excluded.data_json",
            (profile.model_dump_json(),),
        )
