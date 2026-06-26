"use strict";

// If the session cookie expires, every API call 401s — bounce to the login
// page rather than letting the SPA silently break.
(() => {
  const realFetch = window.fetch.bind(window);
  window.fetch = async (...args) => {
    const res = await realFetch(...args);
    if (res.status === 401) {
      window.location.href = "/login";
      throw new Error("session expired");
    }
    return res;
  };
})();

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => [...document.querySelectorAll(sel)];

const esc = (s) => String(s ?? "").replace(/[&<>"']/g,
  (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

const SELECTABLE = new Set(["found", "failed", "skipped"]);

const state = {
  searchId: null,
  searchTimer: null,
  jobs: [],
  sortKey: "score",
  sortAsc: false,
  profileComplete: false,
  applyTimer: null,
  selection: new Set(),
  bulkTimer: null,
  letterJobId: null,
  view: "search",
  apps: [],
  appFilter: "all",
};

function jobById(id) {
  return state.jobs.find(x => x.id === id) || state.apps.find(x => x.id === id);
}

/* ============================ init ============================ */

fetch("/api/config").then(r => r.json()).then(cfg => {
  const el = $("#ai-status");
  if (cfg.ai_available) {
    el.classList.add("on");
    $("#ai-status-text").textContent = "AI active";
    el.title = "Anthropic API key detected — profile analysis, company discovery, scoring, cover letters, and smart form answers are enabled.";
  } else {
    $("#ai-status-text").textContent = "AI off";
    el.title = "No ANTHROPIC_API_KEY — board scraping and basic form filling only.";
  }
});

loadProfile();
pollBulk(true); // resume the bulk strip if a queue is already running
refreshAppsBadge();
setupViewSwitch();

$("#radius").addEventListener("input", (e) => {
  $("#radius-label").textContent = e.target.value;
});

/* ============================ search ============================ */

$("#search-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const checked = (name) =>
    $$(`input[name="${name}"]:checked`).map(c => c.value);

  const body = {
    linkedin_url: $("#linkedin_url").value.trim() || null,
    // profile text comes from the uploaded resume (server-side); see the
    // resume-upload handler. No inline text field anymore.
    interests: $("#interests").value.trim() || null,
    salary_min: $("#salary_min").value ? Number($("#salary_min").value) : null,
    salary_max: $("#salary_max").value ? Number($("#salary_max").value) : null,
    arrangements: checked("arrangement"),
    employment_types: checked("emptype"),
    location: $("#location").value.trim() || null,
    radius_miles: Number($("#radius").value),
  };

  $("#go").disabled = true;
  $("#go").textContent = "Searching…";
  $("#empty-state").classList.add("hidden");
  $("#results").classList.add("hidden");
  $("#progress").classList.remove("hidden");
  state.selection.clear();
  setProgress(0, "Starting search…");

  try {
    const res = await fetch("/api/search", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (!res.ok) throw new Error(await res.text());
    state.searchId = (await res.json()).search_id;
    state.searchTimer = setInterval(pollSearch, 2500);
  } catch (err) {
    setProgress(100, "Failed to start search: " + err.message);
    resetGo();
  }
});

function resetGo() {
  $("#go").disabled = false;
  $("#go").textContent = "Find jobs";
}

function setProgress(pct, msg) {
  $("#bar-fill").style.width = pct + "%";
  $("#progress-pct").textContent = pct + "%";
  $("#progress-msg").textContent = msg;
}

async function pollSearch() {
  try {
    const res = await fetch(`/api/search/${state.searchId}`);
    const s = await res.json();
    setProgress(s.progress, s.message);
    if (s.status === "done" || s.status === "error") {
      clearInterval(state.searchTimer);
      resetGo();
      if (s.status === "done") {
        $("#progress-title").textContent = "Search complete";
        await loadJobs();
      } else {
        $("#progress-title").textContent = "Search failed";
      }
    }
  } catch { /* transient — keep polling */ }
}

/* ============================ results ============================ */

async function loadJobs() {
  const res = await fetch(`/api/search/${state.searchId}/jobs`);
  state.jobs = await res.json();
  $("#result-count").textContent = `· ${state.jobs.length}`;
  $("#results").classList.remove("hidden");
  render();
}

$$("th.sortable").forEach(th => {
  th.addEventListener("click", () => {
    const key = th.dataset.sort;
    if (state.sortKey === key) state.sortAsc = !state.sortAsc;
    else { state.sortKey = key; state.sortAsc = (key === "title" || key === "company"); }
    render();
  });
});

function render() {
  $$("th.sortable").forEach(th => {
    th.classList.toggle("sorted-asc", th.dataset.sort === state.sortKey && state.sortAsc);
    th.classList.toggle("sorted-desc", th.dataset.sort === state.sortKey && !state.sortAsc);
  });

  const sorted = [...state.jobs].sort((a, b) => {
    let va = a[state.sortKey], vb = b[state.sortKey];
    if (va == null) return 1;
    if (vb == null) return -1;
    if (typeof va === "string") { va = va.toLowerCase(); vb = String(vb).toLowerCase(); }
    if (va < vb) return state.sortAsc ? -1 : 1;
    if (va > vb) return state.sortAsc ? 1 : -1;
    return 0;
  });

  // drop selections that are no longer applicable
  for (const id of [...state.selection]) {
    const j = state.jobs.find(x => x.id === id);
    if (!j || !SELECTABLE.has(j.status)) state.selection.delete(id);
  }

  $("#jobs-table tbody").innerHTML = sorted.map(rowHtml).join("");

  // wire row controls
  $$("[data-apply]").forEach(b =>
    b.addEventListener("click", () => applyToJob(Number(b.dataset.apply))));
  $$("[data-mark]").forEach(b =>
    b.addEventListener("click", () =>
      setJobStatus(Number(b.dataset.mark), b.dataset.status)));
  $$("[data-letter]").forEach(b =>
    b.addEventListener("click", () => openLetter(Number(b.dataset.letter))));
  $$(".row-sel").forEach(cb =>
    cb.addEventListener("change", () => {
      const id = Number(cb.dataset.id);
      if (cb.checked) state.selection.add(id);
      else state.selection.delete(id);
      updateBulkBar();
    }));

  updateBulkBar();
  scheduleApplyPolling();
}

function rowHtml(j) {
  const fitClass = j.score == null ? "low" : j.score >= 75 ? "high" : j.score >= 50 ? "mid" : "low";
  const fit = j.score == null
    ? `<span class="fit-num low">—</span>`
    : `<span class="fit-num ${fitClass}">${j.score}</span>
       <div class="fit-meter ${fitClass}" style="color:inherit"><i style="width:${j.score}%"></i></div>` +
      (j.score_reason ? `<div class="fit-reason">${esc(j.score_reason)}</div>` : "");

  const meta = [j.remote, j.job_type].filter(Boolean).join(" · ");

  let url = null;
  try {
    const u = new URL(j.url);
    if (u.protocol === "https:" || u.protocol === "http:") url = u.href;
  } catch { /* ignore bad URLs */ }

  const selectable = SELECTABLE.has(j.status);
  const checkbox = selectable
    ? `<input type="checkbox" class="row-sel" data-id="${j.id}" ${state.selection.has(j.id) ? "checked" : ""}>`
    : "";

  return `<tr data-job-id="${j.id}">
    <td class="sel-col">${checkbox}</td>
    <td class="fit">${fit}</td>
    <td>
      <div class="role-title">${esc(j.title)}</div>
      ${meta ? `<div class="role-meta">${esc(meta)}</div>` : ""}
      ${url ? `<a class="posting-link" href="${esc(url)}" target="_blank" rel="noopener noreferrer">View posting ↗</a>` : ""}
    </td>
    <td>${esc(j.company)}</td>
    <td>${esc(j.location ?? "—")}</td>
    <td class="salary">${esc(j.salary_text ?? "—")}</td>
    <td><span class="tag ${esc(j.source)}">${esc(prettySource(j.source))}</span></td>
    <td class="apply-cell">${applyCellHtml(j)}</td>
  </tr>`;
}

function applyCellHtml(j) {
  const note = j.apply_note ? `<div class="apply-note">${esc(j.apply_note)}</div>` : "";
  const letterBtn = `<button class="btn mini" data-letter="${j.id}" title="View / write the AI-tailored cover letter">✉ Letter</button>`;
  switch (j.status) {
    case "queued":
      return `<span class="status-pill queued">Queued</span>${note}
        <div class="apply-actions">
          <button class="btn mini" data-mark="${j.id}" data-status="found">Cancel</button>
          ${letterBtn}
        </div>`;
    case "applying":
      return `<span class="status-pill applying">Filling / in browser</span>${note}
        <div class="apply-actions">
          <button class="btn mini" data-mark="${j.id}" data-status="applied">✓ Mark applied</button>
          <button class="btn mini" data-mark="${j.id}" data-status="skipped">Skip</button>
        </div>`;
    case "applied":
      return `<span class="status-pill applied">Applied ✓</span>${note}
        <div class="apply-actions">${letterBtn}</div>`;
    case "failed":
      return `<span class="status-pill failed">Failed</span>${note}
        <div class="apply-actions">
          <button class="btn row-apply" data-apply="${j.id}">Retry</button>
          <button class="btn mini" data-mark="${j.id}" data-status="skipped">Skip</button>
          ${letterBtn}
        </div>`;
    case "skipped":
      return `<span class="status-pill skipped">Skipped</span>${note}
        <div class="apply-actions">
          <button class="btn mini" data-mark="${j.id}" data-status="found">Restore</button>
        </div>`;
    default: {
      const disabled = state.profileComplete ? "" : "disabled";
      const title = state.profileComplete
        ? "Opens a browser window and fills the application from your profile"
        : "Set up your application profile first (top right)";
      return `<div class="apply-actions">
        <button class="btn row-apply" data-apply="${j.id}" ${disabled} title="${title}">Apply</button>
        ${letterBtn}
      </div>${note}`;
    }
  }
}

function prettySource(s) {
  return {
    linkedin: "LinkedIn", indeed: "Indeed", zip_recruiter: "ZipRecruiter",
    glassdoor: "Glassdoor", google: "Google Jobs", company_site: "Company site",
  }[s] ?? s;
}

/* ============================ single apply ============================ */

async function applyToJob(jobId) {
  try {
    const res = await fetch(`/api/jobs/${jobId}/apply`, { method: "POST" });
    if (!res.ok) {
      alert((await res.json()).detail ?? "apply failed");
      return;
    }
    patchJob(jobId, { status: "applying", apply_note: "Opening posting…" });
    rerender();
    refreshAppsBadge();
  } catch (err) {
    alert("Could not start application: " + err.message);
  }
}

async function setJobStatus(jobId, status) {
  await fetch(`/api/jobs/${jobId}/status`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ status, note: "" }),
  });
  patchJob(jobId, { status, apply_note: null });
  rerender();
  refreshAppsBadge();
}

/* re-render whichever view is active */
function rerender() {
  if (state.view === "applications") loadApplications();
  else render();
}

function patchJob(jobId, patch) {
  for (const arr of [state.jobs, state.apps]) {
    const j = arr.find(x => x.id === jobId);
    if (j) Object.assign(j, patch);
  }
}

/* poll rows that are mid-application so notes/status stay live */
function scheduleApplyPolling() {
  const active = state.jobs.some(j => j.status === "applying");
  if (state.applyTimer) { clearInterval(state.applyTimer); state.applyTimer = null; }
  if (!active) return;
  state.applyTimer = setInterval(async () => {
    let changed = false;
    for (const j of state.jobs.filter(x => x.status === "applying")) {
      try {
        const fresh = await (await fetch(`/api/jobs/${j.id}`)).json();
        if (fresh.status !== j.status || fresh.apply_note !== j.apply_note) {
          Object.assign(j, fresh);
          changed = true;
        }
      } catch { /* transient */ }
    }
    if (changed) render();
  }, 3000);
}

/* ============================ bulk apply ============================ */

$("#select-good").addEventListener("click", () => {
  for (const j of state.jobs) {
    if (SELECTABLE.has(j.status) && j.score != null && j.score >= 75) {
      state.selection.add(j.id);
    }
  }
  render();
});

$("#select-all").addEventListener("change", (e) => {
  for (const j of state.jobs) {
    if (!SELECTABLE.has(j.status)) continue;
    if (e.target.checked) state.selection.add(j.id);
    else state.selection.delete(j.id);
  }
  render();
});

function updateBulkBar() {
  const n = state.selection.size;
  $("#sel-count").textContent = `${n} selected`;
  $("#sel-count").classList.toggle("hidden", n === 0);
  const btn = $("#bulk-apply");
  btn.classList.toggle("hidden", n === 0);
  btn.textContent = `Apply to ${n} selected`;
  btn.disabled = !state.profileComplete;
  btn.title = state.profileComplete
    ? "Queues the selected jobs; the apply worker processes them one at a time, best fit first"
    : "Set up your application profile first (top right)";
}

$("#bulk-apply").addEventListener("click", async () => {
  const ids = [...state.selection];
  if (!ids.length) return;
  try {
    const res = await fetch("/api/bulk-apply", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ job_ids: ids }),
    });
    if (!res.ok) {
      alert((await res.json()).detail ?? "bulk apply failed");
      return;
    }
    for (const id of ids) patchJob(id, { status: "queued", apply_note: null });
    state.selection.clear();
    render();
    pollBulk(true);
  } catch (err) {
    alert("Could not start bulk apply: " + err.message);
  }
});

$("#bulk-stop").addEventListener("click", async () => {
  await fetch("/api/bulk-apply/stop", { method: "POST" });
  $("#bulk-msg").textContent = "Stopping after the current application…";
});

let lastBulkDone = -1;

function pollBulk(start) {
  if (start && state.bulkTimer) return; // already polling
  const tick = async () => {
    try {
      const s = await (await fetch("/api/bulk-apply/status")).json();
      const strip = $("#bulk-status");
      if (s.active) {
        strip.classList.remove("hidden");
        const cur = s.current
          ? ` — current: ${s.current.title} @ ${s.current.company}` : "";
        $("#bulk-msg").textContent = `Bulk apply: ${s.done}/${s.total} done${cur}`;
        if (s.done !== lastBulkDone) {
          lastBulkDone = s.done;
          refreshAppsBadge();
          if (state.view === "applications") loadApplications();
          else if (state.searchId) await loadJobs(); // refresh row statuses
        }
      } else {
        strip.classList.add("hidden");
        if (state.bulkTimer) {
          clearInterval(state.bulkTimer);
          state.bulkTimer = null;
          lastBulkDone = -1;
          refreshAppsBadge();
          if (state.view === "applications") loadApplications();
          else if (state.searchId) await loadJobs(); // final refresh
        }
      }
    } catch { /* transient */ }
  };
  if (!state.bulkTimer) {
    state.bulkTimer = setInterval(tick, 3000);
    tick();
  }
}

/* ============================ cover letters ============================ */

async function openLetter(jobId) {
  const j = jobById(jobId);
  state.letterJobId = jobId;
  $("#letter-job").textContent = j ? `${j.title} — ${j.company}` : "";
  $("#letter-overlay").classList.remove("hidden");
  if (j?.cover_letter) {
    showLetter(j.cover_letter);
  } else {
    await fetchLetter(jobId, false);
  }
}

async function fetchLetter(jobId, force) {
  const body = $("#letter-body");
  body.classList.add("loading");
  body.textContent = "Writing a tailored letter from your profile and the posting…";
  $("#letter-regen").disabled = true;
  $("#letter-copy").disabled = true;
  try {
    const res = await fetch(`/api/jobs/${jobId}/cover-letter`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ force }),
    });
    if (!res.ok) throw new Error((await res.json()).detail ?? "generation failed");
    const data = await res.json();
    patchJob(jobId, { cover_letter: data.cover_letter });
    showLetter(data.cover_letter);
  } catch (err) {
    body.classList.add("loading");
    body.textContent = "Couldn't write the letter: " + err.message;
    $("#letter-regen").disabled = false;
  }
}

function showLetter(text) {
  const body = $("#letter-body");
  body.classList.remove("loading");
  body.textContent = text;
  $("#letter-regen").disabled = false;
  $("#letter-copy").disabled = false;
  $("#letter-status").textContent = "";
}

$("#letter-regen").addEventListener("click", () => {
  if (state.letterJobId != null) fetchLetter(state.letterJobId, true);
});

$("#letter-copy").addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText($("#letter-body").textContent);
    $("#letter-status").textContent = "Copied ✓";
    setTimeout(() => { $("#letter-status").textContent = ""; }, 2500);
  } catch {
    $("#letter-status").textContent = "Copy failed — select the text manually";
  }
});

$("#close-letter").addEventListener("click", () => {
  $("#letter-overlay").classList.add("hidden");
});
$("#letter-overlay").addEventListener("click", (e) => {
  if (e.target === $("#letter-overlay")) $("#letter-overlay").classList.add("hidden");
});

/* ============================ profile ============================ */

const PROFILE_FIELDS = ["first_name", "last_name", "email", "phone", "location",
  "current_company", "linkedin_url", "website", "notes"];

async function loadProfile() {
  const p = await (await fetch("/api/profile")).json();
  state.profileComplete = p.complete;
  for (const f of PROFILE_FIELDS) $(`#p_${f}`).value = p[f] ?? "";
  $("#p_work_authorized").checked = p.work_authorized;
  $("#p_needs_sponsorship").checked = p.needs_sponsorship;
  $("#p_auto_submit").checked = p.auto_submit;
  $("#p_include_cover_letters").checked = p.include_cover_letters ?? true;
  setResumeStatus(p.resume_name, p.resume_words);
}

/* reflect the on-file resume in both the search form and the profile modal */
function setResumeStatus(name, words) {
  if (name) {
    const w = words ? ` · ${words.toLocaleString()} words read` : "";
    $("#search-resume-status").textContent = `✓ ${name}${w} — the AI will use this`;
    $("#resume-status").textContent = `On file: ${name}${w}`;
    $("#resume-pick").textContent = "Replace resume";
  } else {
    $("#search-resume-status").textContent = "The AI learns about you from this. PDF, DOCX, or TXT.";
    $("#resume-status").textContent = "No resume uploaded yet";
  }
}

/* shared upload — used by the search picker and the profile modal */
async function uploadResume(file, statusEl, busyText) {
  if (!file) return;
  const original = statusEl.textContent;
  statusEl.textContent = busyText;
  const form = new FormData();
  form.append("file", file);
  try {
    const res = await fetch("/api/profile/resume", { method: "POST", body: form });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail ?? "upload failed");
    await loadProfile();  // sync resume status across both views
  } catch (err) {
    statusEl.textContent = "⚠ " + err.message;
    statusEl.title = err.message;
    // leave the explicit error visible; don't overwrite with original
    if (statusEl.textContent === busyText) statusEl.textContent = original;
  }
}

$("#resume-pick").addEventListener("click", () => $("#search_resume").click());
$("#search_resume").addEventListener("change", (e) =>
  uploadResume(e.target.files[0], $("#search-resume-status"), "Reading resume…"));

$("#open-profile").addEventListener("click", () => {
  $("#profile-overlay").classList.remove("hidden");
});
$("#close-profile").addEventListener("click", closeProfile);
$("#profile-overlay").addEventListener("click", (e) => {
  if (e.target === $("#profile-overlay")) closeProfile();
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") {
    closeProfile();
    $("#letter-overlay").classList.add("hidden");
  }
});

function closeProfile() {
  $("#profile-overlay").classList.add("hidden");
}

$("#p_resume").addEventListener("change", (e) =>
  uploadResume(e.target.files[0], $("#resume-status"), "Reading resume…"));

$("#profile-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const body = Object.fromEntries(
    PROFILE_FIELDS.map(f => [f, $(`#p_${f}`).value.trim()]));
  body.work_authorized = $("#p_work_authorized").checked;
  body.needs_sponsorship = $("#p_needs_sponsorship").checked;
  body.auto_submit = $("#p_auto_submit").checked;
  body.include_cover_letters = $("#p_include_cover_letters").checked;

  const res = await fetch("/api/profile", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  const data = await res.json();
  state.profileComplete = data.complete;
  $("#profile-saved").textContent = data.complete
    ? "Saved ✓" : "Saved — add name + email to enable Apply";
  setTimeout(() => { $("#profile-saved").textContent = ""; }, 4000);
  render();
});

/* ============================ applications tracker ============================ */

function setupViewSwitch() {
  $$(".navtab").forEach(tab => {
    tab.addEventListener("click", () => switchView(tab.dataset.view));
  });
  $$("#tracker-filters .filter-pill").forEach(pill => {
    pill.addEventListener("click", () => {
      state.appFilter = pill.dataset.filter;
      $$("#tracker-filters .filter-pill").forEach(p =>
        p.classList.toggle("active", p === pill));
      renderApps();
    });
  });
}

function switchView(view) {
  state.view = view;
  $$(".navtab").forEach(t => t.classList.toggle("active", t.dataset.view === view));
  $("#search-view").classList.toggle("hidden", view !== "search");
  $("#applications-view").classList.toggle("hidden", view !== "applications");
  if (view === "applications") loadApplications();
}

async function refreshAppsBadge() {
  try {
    const c = await (await fetch("/api/applications/count")).json();
    const badge = $("#apps-badge");
    const n = c.total || 0;
    badge.textContent = n;
    badge.classList.toggle("hidden", n === 0);
  } catch { /* transient */ }
}

async function loadApplications() {
  try {
    const data = await (await fetch("/api/applications")).json();
    state.apps = data.applications;
    renderStats(data.counts);
    renderApps();
    ensureTrackerPoll();
  } catch { /* transient */ }
}

/* keep in-progress tracker rows live (e.g. a Retry started from here) */
function ensureTrackerPoll() {
  const active = state.view === "applications" &&
    state.apps.some(j => j.status === "applying");
  if (state.appsTimer) { clearInterval(state.appsTimer); state.appsTimer = null; }
  if (!active) return;
  state.appsTimer = setInterval(() => {
    if (state.view !== "applications") {
      clearInterval(state.appsTimer); state.appsTimer = null; return;
    }
    loadApplications();
  }, 3000);
}

function renderStats(counts) {
  const active = (counts.applying || 0) + (counts.queued || 0);
  const cards = [
    { k: "Applied", n: counts.applied || 0, cls: "applied" },
    { k: "In progress", n: active, cls: "active" },
    { k: "Needs attention", n: counts.failed || 0, cls: "failed" },
    { k: "Total tracked", n: counts.total || 0, cls: "total" },
  ];
  $("#stat-row").innerHTML = cards.map(c =>
    `<div class="stat ${c.cls}"><div class="n">${c.n}</div><div class="k">${c.k}</div></div>`
  ).join("");
}

const FILTER_MATCH = {
  all: () => true,
  applied: (j) => j.status === "applied",
  active: (j) => j.status === "applying" || j.status === "queued",
  failed: (j) => j.status === "failed",
  skipped: (j) => j.status === "skipped",
};

function renderApps() {
  const match = FILTER_MATCH[state.appFilter] || FILTER_MATCH.all;
  const rows = state.apps.filter(match);

  $("#tracker-empty").classList.toggle("hidden", rows.length > 0);
  $("#tracker-table-wrap").classList.toggle("hidden", rows.length === 0);

  $("#apps-table tbody").innerHTML = rows.map(appRowHtml).join("");

  $$("#apps-table [data-apply]").forEach(b =>
    b.addEventListener("click", () => applyToJob(Number(b.dataset.apply))));
  $$("#apps-table [data-mark]").forEach(b =>
    b.addEventListener("click", () => setJobStatus(Number(b.dataset.mark), b.dataset.status)));
  $$("#apps-table [data-letter]").forEach(b =>
    b.addEventListener("click", () => openLetter(Number(b.dataset.letter))));
  $$("#apps-table [data-delete]").forEach(b =>
    b.addEventListener("click", () => deleteApplication(Number(b.dataset.delete))));
}

async function deleteApplication(jobId) {
  const j = state.apps.find(x => x.id === jobId);
  const label = j ? `${j.title} — ${j.company}` : "this application";
  if (!confirm(`Delete "${label}" from your tracker?\n\nThis permanently removes the record and can't be undone.`)) return;
  try {
    const res = await fetch(`/api/jobs/${jobId}`, { method: "DELETE" });
    if (!res.ok) throw new Error((await res.json()).detail ?? "delete failed");
    state.apps = state.apps.filter(x => x.id !== jobId);  // optimistic
    renderApps();
    loadApplications();   // resync stats + counts
    refreshAppsBadge();
  } catch (err) {
    alert("Could not delete: " + err.message);
  }
}

function appRowHtml(j) {
  let url = null;
  try {
    const u = new URL(j.url);
    if (u.protocol === "https:" || u.protocol === "http:") url = u.href;
  } catch { /* ignore */ }
  const link = url
    ? `<a class="posting-link" href="${esc(url)}" target="_blank" rel="noopener noreferrer">View ↗</a>`
    : "";

  const statusLabel = {
    applied: "Applied ✓", applying: "In browser", queued: "Queued",
    failed: "Failed", skipped: "Skipped",
  }[j.status] || j.status;

  const note = j.apply_note ? `<div class="apply-note">${esc(j.apply_note)}</div>` : "";
  const letterBtn = `<button class="btn mini" data-letter="${j.id}">✉ Letter</button>`;

  let actions = "";
  switch (j.status) {
    case "applied":
      actions = `${letterBtn}<button class="btn mini" data-mark="${j.id}" data-status="found">Undo</button>`;
      break;
    case "applying":
      actions = `<button class="btn mini" data-mark="${j.id}" data-status="applied">✓ Applied</button>
                 <button class="btn mini" data-mark="${j.id}" data-status="skipped">Skip</button>`;
      break;
    case "queued":
      actions = `<button class="btn mini" data-mark="${j.id}" data-status="found">Cancel</button>`;
      break;
    case "failed":
      actions = `<button class="btn row-apply" data-apply="${j.id}">Retry</button>
                 <button class="btn mini" data-mark="${j.id}" data-status="skipped">Skip</button>${letterBtn}`;
      break;
    case "skipped":
      actions = `<button class="btn mini" data-mark="${j.id}" data-status="found">Restore</button>`;
      break;
  }
  // every row can be permanently removed from the tracker
  actions += `<button class="btn mini danger" data-delete="${j.id}" title="Permanently remove this application record">Delete</button>`;

  return `<tr>
    <td><span class="status-pill ${esc(j.status)}">${esc(statusLabel)}</span></td>
    <td><div class="role-title">${esc(j.title)}</div>${link}</td>
    <td>${esc(j.company)}</td>
    <td>${esc(j.location ?? "—")}</td>
    <td class="salary">${esc(j.salary_text ?? "—")}</td>
    <td>${fmtApplied(j.applied_at)}</td>
    <td><span class="tag ${esc(j.source)}">${esc(prettySource(j.source))}</span></td>
    <td class="apply-cell"><div class="apply-actions">${actions}</div>${note}</td>
  </tr>`;
}

function fmtApplied(ts) {
  if (!ts) return "—";
  // SQLite datetime('now') is UTC, space-separated; normalize to ISO.
  const d = new Date(ts.replace(" ", "T") + "Z");
  if (isNaN(d)) return "—";
  const date = d.toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" });
  const days = Math.floor((Date.now() - d.getTime()) / 86400000);
  const rel = days <= 0 ? "today" : days === 1 ? "yesterday" : `${days}d ago`;
  return `<div class="applied-date">${date}<span class="rel">${rel}</span></div>`;
}
