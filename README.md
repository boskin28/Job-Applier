# Job Applier

AI-assisted job search and application. Scrapes LinkedIn, Indeed, ZipRecruiter,
Glassdoor, and Google Jobs; uses a Claude web-search agent to discover companies
matching your interests and pull postings from their careers pages; scores every
job 0–100 for fit; and **fills out applications for you** — one click opens the
posting in a browser, navigates to the application form, and fills it from your
saved profile (you review and hit submit, unless you enable auto-submit).

## Setup

```powershell
# 1. Python 3.10–3.13 venv (3.14 won't work — jobspy's pinned numpy lacks wheels).
#    If you only have 3.14, use uv to fetch a toolchain:
python -m pip install --user uv
python -m uv venv --python 3.12 venv
python -m uv pip install --python venv -r requirements.txt
.\venv\Scripts\python.exe -m playwright install chromium

# 2. (Recommended) enable the AI features
copy .env.example .env     # then put your Anthropic API key in .env

# 3. Run
.\venv\Scripts\python.exe -m uvicorn app.main:app --port 9000
```

Open <http://localhost:9000>. The site is password-protected — sign in with the
credentials from `.env` (defaults: **admin / jobapplier**). **Change these
before hosting** by setting `JOBAPPLIER_USERNAME` / `JOBAPPLIER_PASSWORD` in
`.env`. A **Log out** button is in the top-right.

Without an `ANTHROPIC_API_KEY` the app runs in basic mode: boards are still
scraped and forms still filled from your profile, but there's no profile
analysis, company discovery, relevance scoring, or AI answers to custom
screening questions.

## Using it

1. **Application profile** (top right) — name, contact, links, resume upload,
   work-authorization answers, and notes the AI can use for custom questions.
   Required before the Apply button activates.
2. **New search** (left panel) — LinkedIn URL, a **resume upload** (PDF/DOCX/TXT
   — its text is what the AI learns about you from, and the same file fills
   applications), interests, salary band, arrangement + employment type,
   location + radius. Blank fields are ignored. Uploading a resume in either
   place (search or profile) sets it everywhere. Resumes with no readable text
   (e.g. scanned-image PDFs) are rejected with a clear message.
3. **Results** — sortable table with fit score (and the AI's one-line reason),
   salary, source, and posting link.
4. **Apply** — opens a Chromium window on the posting, follows "apply" links to
   the company's ATS (Greenhouse, Lever, Ashby, Workable, SmartRecruiters, …),
   fills the form (including resume upload and work-auth dropdowns; unmapped
   required questions are answered by Claude from your notes), then leaves the
   window open for you to review and submit. Mark the job applied / skipped in
   the table. Enable **auto-submit** in your profile to have it submitted for
   you when every field was filled.
5. **Bulk apply** — tick rows (or *Select fit ≥ 75*) and hit **Apply to N
   selected**. Jobs queue and a worker processes them one at a time, best fit
   first. With auto-submit ON the run is fully unattended: filled → submitted →
   next, and anything that can't be completed is flagged *failed* with a note
   and skipped past. With auto-submit OFF it's a review conveyor: each window
   opens pre-filled, you submit, and closing it advances the queue. *Stop after
   current* cancels the rest.
6. **Cover letters** — the ✉ Letter button on any row writes a letter tailored
   to that posting from your profile, pasted resume text, and the job
   description (grounded — it never invents experience). Review, regenerate, or
   copy it; the apply engine pastes the same letter into cover-letter fields it
   encounters on forms. Toggle off in your profile if unwanted.
7. **Applications tracker** — the **Applications** tab in the top nav (with a
   live count badge) aggregates every job you've acted on across *all* searches:
   summary cards (applied / in progress / needs attention / total), status
   filters, the date you applied, cover-letter access, and per-row actions
   (mark applied, retry, skip, undo, and **Delete** to permanently remove a
   record). **Export CSV** downloads the whole log. Deduplicated by posting URL,
   so the same job found in two searches shows once (at its furthest-along
   status).

LinkedIn Easy Apply and Indeed Apply sit behind logins — for those the window
opens on the posting for manual completion (in unattended bulk runs they're
marked skipped instead).

## How a search runs (`app/pipeline.py`)

1. **Search plan** — Claude (with web search) analyzes your profile and
   produces 3–6 job-board search terms plus a candidate summary.
2. **Board scraping** — `python-jobspy` queries all five boards per term with
   your filters. Boards that rate-limit are skipped, not fatal.
3. **Company discovery** — a Claude agent with web-search + web-fetch finds
   companies matching your interests near your location and extracts verified
   open roles from their careers pages.
4. **Filtering** — salary band and arrangement; unknown data is kept.
5. **Scoring** — Claude scores every job 0–100 with a one-line reason.

## Project layout

```
app/
  main.py        FastAPI endpoints + serves the UI
  auth.py        site-wide password login (session cookie + login page)
  models.py      SearchCriteria / Job / ApplicationProfile schemas
  database.py    SQLite (searches, jobs + status pipeline, profile)
  pipeline.py    background search orchestration
  ai.py          all Claude API calls (plan, discovery agent, scoring, Q&A)
  resume.py      resume text extraction (PDF / DOCX / TXT)
  apply.py       Playwright auto-apply engine
  scrapers/
    boards.py    python-jobspy wrapper + hard filters
static/          single-page UI (vanilla HTML/CSS/JS)
tests/
  run_apply_test.py    headless smoke test of the apply engine
  run_resume_test.py   resume extraction tests (PDF/DOCX/TXT + scanned-PDF reject)
data/            uploaded resume
jobs.db          created on first run
```

## Notes & limitations

- **LinkedIn profiles** can't be scraped directly (auth wall) — uploading your
  resume gives far better results than the profile URL alone.
- **Board scraping is best-effort**: Glassdoor and ZipRecruiter rate-limit
  aggressively and often return nothing.
- **Auto-apply is best-effort**: standard ATS forms (Greenhouse/Lever/Ashby
  style) fill well; bespoke multi-page forms (Workday especially) may only
  partially fill — the field count and anything needing attention is reported
  per job. Always review before submitting; auto-submit only fires when every
  field was handled.
- **Company-site focus:** AI company discovery is the priority channel — it
  searches ~14+ matching companies, pulls multiple roles from each careers
  page/ATS, and prefers direct application URLs (tagged *Company site* in
  results). It's the thorough stage, so it takes the longest in a search.
- **AI model:** all AI tasks use **Claude Sonnet 4.6** by default — the best
  cost/quality balance for search, scoring, and short writing. Override with
  env vars: `JOBAPPLIER_SMART_MODEL` (plan, company discovery, cover letters)
  and `JOBAPPLIER_FAST_MODEL` (scoring, form answers). For max savings set
  `JOBAPPLIER_FAST_MODEL=claude-haiku-4-5`; for top quality set both to
  `claude-opus-4-8`.
- **API cost:** with Sonnet 4.6, a full AI search (plan + the deeper company
  discovery + scoring) measures roughly **$1–2** depending on how far discovery
  explores; the exact figure is appended to every search-complete message. A
  tailored cover letter is ~$0.02–0.04; AI answers to custom form questions are
  about a cent per application. Searches without an API key are free.
- Salary figures quoted hourly are annualized (×2080). Indeed assumes USA.
- Job status pipeline: `found → applying → applied / failed / skipped`,
  stored per job in SQLite.

## Hosting & privacy

All personal data lives in two places, both git-ignored so they won't be
committed: **`jobs.db`** (searches, jobs, applications, and your profile —
name, email, phone, resume text) and **`data/`** (the uploaded resume file).
To wipe everything and start clean, delete both — the database is recreated
empty on the next start:

```powershell
Remove-Item jobs.db; Remove-Item -Recurse data
```

Individual application records can also be removed from the **Applications**
tab with the per-row **Delete** button.

**Access is gated by a single hardcoded login** (`JOBAPPLIER_USERNAME` /
`JOBAPPLIER_PASSWORD`, signed session cookie — see [`app/auth.py`](app/auth.py)).
Set strong values in `.env` before hosting, and set `JOBAPPLIER_SECURE_COOKIE=1`
when serving over HTTPS. That keeps strangers out, but a few things still hold:

- **It's one shared account, not multi-user.** Everyone who logs in shares the
  same profile and application list — fine for you (and people you trust with
  the password), not for a multi-tenant service.
- **Your API key spends on every logged-in user's searches.** Anyone with the
  password can trigger AI searches and cover-letter generation billed to your
  key.
- **Auto-apply launches a real browser on the server.** It's designed for a
  desktop where you watch and submit; on a headless host the visible-browser
  flow won't work as intended.

For a true multi-user service you'd add per-user accounts, rate limiting, and a
server-appropriate apply strategy. For personal use — local, or a private host
behind the login — it works as-is.
