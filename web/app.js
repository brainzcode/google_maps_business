/* ============================================================================
   pindrop — frontend controller
   talks to the FastAPI backend, streams live progress over SSE, and renders
   results into the monochrome UI.
   ========================================================================= */

const $ = (id) => document.getElementById(id);

const el = {
  apiStatus: $("apiStatus"),
  apiStatusText: document.querySelector(".nav__status-text"),
  form: $("scrapeForm"),
  query: $("queryInput"),
  scrapeBtn: $("scrapeBtn"),

  tabSingle: $("tabSingle"),
  tabBatch: $("tabBatch"),
  tabRuns: $("tabRuns"),
  batchPanel: $("batchPanel"),
  runsPanel: $("runsPanel"),
  runsList: $("runsList"),
  runsCount: $("runsCount"),
  runsRefresh: $("runsRefresh"),
  unlimitedBtn: $("unlimitedBtn"),
  batchQueries: $("batchQueries"),
  batchProxies: $("batchProxies"),
  batchCount: $("batchCount"),
  batchBtn: $("batchBtn"),

  optionsToggle: $("optionsToggle"),
  optionsPanel: $("optionsPanel"),
  maxResults: $("maxResults"),
  resultsHint: $("resultsHint"),
  zoom: $("zoom"),
  zoomLabel: $("zoomLabel"),
  lang: $("lang"),
  center: $("center"),
  proxy: $("proxy"),
  headless: $("headless"),
  enrichEmails: $("enrichEmails"),

  run: $("runSection"),
  phasePill: $("phasePill"),
  phaseLabel: $("phaseLabel"),
  runQuery: $("runQuery"),
  runTimer: $("runTimer"),
  cancelBtn: $("cancelBtn"),
  newBtn: $("newBtn"),
  progress: $("progress"),
  progressFill: $("progressFill"),
  cFound: $("cFound"),
  cExtracted: $("cExtracted"),
  cSaved: $("cSaved"),
  cTarget: $("cTarget"),

  queryStrip: $("queryStrip"),
  resultsTable: $("resultsTable"),
  tableNote: $("tableNote"),
  cQueries: $("cQueries"),
  cQueriesWrap: $("cQueriesWrap"),

  stats: $("stats"),
  sTotal: $("sTotal"),
  sPhone: $("sPhone"),
  sSite: $("sSite"),
  sEmail: $("sEmail"),
  sRating: $("sRating"),

  exportbar: $("exportbar"),
  saveBtn: $("saveBtn"),
  enrichBtn: $("enrichBtn"),
  tableCard: $("tableCard"),
  resultsBody: $("resultsBody"),
  emptyState: $("emptyState"),
  activity: $("activity"),
  activityBody: $("activityBody"),
  toasts: $("toasts"),
};

const state = {
  jobId: null,
  es: null,
  seen: new Set(),    // dedup keys of rendered businesses
  count: 0,           // total businesses seen (rows may be trimmed from the DOM)
  timer: null,
  terminalPoll: null,
  startedAt: 0,
  active: false,
  mode: "single",     // "single" | "batch"
  isBatch: false,     // whether the running job is a batch
  batchValid: false,
  showAll: false,    // user opted into rendering every row
  enriching: false,  // an email-enrichment pass is in flight
  workers: new Map(), // worker id -> { el, label, num, count }
};

// A 1000-query batch yields tens of thousands of rows; keep the DOM bounded and
// point people at the export for the full set.
const MAX_RENDERED_ROWS = 300;

const PHASE_TEXT = {
  queued: "queued",
  starting: "starting",
  loading: "loading maps",
  searching: "searching",
  scrolling: "scrolling results",
  extracting: "extracting",
  scraping: "scraping",
  enriching: "finding emails",
  done: "complete",
  failed: "failed",
  cancelled: "cancelled",
  interrupted: "interrupted",
};
const INDETERMINATE_PHASES = new Set(["queued", "starting", "loading", "searching", "scrolling"]);
const TERMINAL_PHASES = new Set(["done", "failed", "cancelled", "interrupted"]);

/* ── helpers ──────────────────────────────────────────────────────────────── */

function fmtInt(n) {
  return (n ?? 0).toLocaleString("en-US");
}

function safeUrl(raw) {
  if (!raw) return null;
  let u = String(raw).trim();
  if (!/^https?:\/\//i.test(u)) u = "https://" + u;
  try {
    const parsed = new URL(u);
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return null;
    return parsed.href;
  } catch {
    return null;
  }
}

function hostOf(url) {
  try {
    return new URL(url).hostname.replace(/^www\./, "");
  } catch {
    return url;
  }
}

function toast(message, type = "info", ttl = 4600) {
  const t = document.createElement("div");
  t.className = "toast" + (type === "error" ? " toast--error" : "");
  const dot = document.createElement("span");
  dot.className = "toast__dot";
  const span = document.createElement("span");
  span.textContent = message;
  t.append(dot, span);
  el.toasts.appendChild(t);
  setTimeout(() => {
    t.classList.add("out");
    setTimeout(() => t.remove(), 360);
  }, ttl);
}

/* ── health ───────────────────────────────────────────────────────────────── */

async function checkHealth() {
  try {
    const r = await fetch("/api/health");
    if (!r.ok) throw new Error();
    el.apiStatus.classList.remove("down");
    el.apiStatus.classList.add("ok");
    if (el.apiStatusText) el.apiStatusText.textContent = "online";
  } catch {
    el.apiStatus.classList.remove("ok");
    el.apiStatus.classList.add("down");
    if (el.apiStatusText) el.apiStatusText.textContent = "offline";
  }
}

/* ── options wiring ───────────────────────────────────────────────────────── */

el.optionsToggle.addEventListener("click", () => {
  const open = el.optionsPanel.hasAttribute("hidden");
  if (open) el.optionsPanel.removeAttribute("hidden");
  else el.optionsPanel.setAttribute("hidden", "");
  el.optionsToggle.setAttribute("aria-expanded", String(open));
});

// 0 (or blank) means unlimited — scrape until Google reports the end of the list.
function maxResultsValue() {
  const n = parseInt(el.maxResults.value, 10);
  return Number.isFinite(n) && n > 0 ? n : 0;
}

function syncLimitHint() {
  const n = maxResultsValue();
  el.resultsHint.innerHTML = n
    ? `up to <b>${fmtInt(n)}</b> per query`
    : `<b>unlimited</b> per query`;
  el.unlimitedBtn.classList.toggle("ghostbtn--accent", n === 0);
  if (state.mode === "batch") updateBatchValidity();
}

el.maxResults.addEventListener("input", syncLimitHint);
el.unlimitedBtn.addEventListener("click", () => {
  el.maxResults.value = maxResultsValue() === 0 ? "50" : "0";
  syncLimitHint();
});
el.zoom.addEventListener("input", () => {
  el.zoomLabel.textContent = el.zoom.value;
});

/* ── tabs + batch wiring ──────────────────────────────────────────────────── */

function setMode(mode) {
  state.mode = mode;
  const tabs = { single: el.tabSingle, batch: el.tabBatch, runs: el.tabRuns };
  const panels = { single: el.form, batch: el.batchPanel, runs: el.runsPanel };
  for (const [name, tab] of Object.entries(tabs)) {
    const on = name === mode;
    tab.classList.toggle("active", on);
    tab.setAttribute("aria-selected", String(on));
    panels[name].toggleAttribute("hidden", !on);
  }
  document.body.classList.toggle("mode-batch", mode === "batch");
  if (mode === "batch") { el.batchQueries.focus(); updateBatchValidity(); }
  else if (mode === "runs") loadRuns();
  else el.query.focus();
}

el.tabSingle.addEventListener("click", () => setMode("single"));
el.tabBatch.addEventListener("click", () => setMode("batch"));
el.tabRuns.addEventListener("click", () => setMode("runs"));
el.runsRefresh.addEventListener("click", loadRuns);

/* ── runs browser — everything stored in the database ─────────────────────── */

const RUN_STATUS_TEXT = {
  running: "running", completed: "complete", failed: "failed",
  cancelled: "cancelled", interrupted: "interrupted", queued: "queued",
};

function relTime(ts) {
  if (!ts) return "—";
  const s = Math.max(0, Date.now() / 1000 - ts);
  if (s < 60) return "just now";
  if (s < 3600) return `${Math.floor(s / 60)}m ago`;
  if (s < 86400) return `${Math.floor(s / 3600)}h ago`;
  return `${Math.floor(s / 86400)}d ago`;
}

function runTitle(run) {
  const qs = (run.queries || []).map((q) => q.query);
  if (!qs.length) return run.query || "(no query)";
  return qs.length === 1 ? qs[0] : `${qs[0]}  +${fmtInt(qs.length - 1)} more`;
}

async function loadRuns() {
  el.runsCount.textContent = "loading runs…";
  let runs = [];
  try {
    const r = await fetch("/api/jobs");
    runs = (await r.json()).jobs || [];
  } catch {
    el.runsCount.textContent = "could not reach the server";
    return;
  }

  el.runsList.innerHTML = "";
  const total = runs.reduce((a, r) => a + (r.count || 0), 0);
  el.runsCount.textContent = runs.length
    ? `${fmtInt(runs.length)} run${runs.length === 1 ? "" : "s"} · ${fmtInt(total)} businesses stored`
    : "no runs stored yet";

  if (!runs.length) {
    const empty = document.createElement("div");
    empty.className = "runs-empty";
    empty.textContent = "runs you start will be saved here automatically";
    el.runsList.appendChild(empty);
    return;
  }
  runs.forEach((run) => el.runsList.appendChild(renderRun(run)));
}

function renderRun(run) {
  const row = document.createElement("div");
  row.className = "runrow " + (run.status || "");

  const dot = document.createElement("span");
  dot.className = "runrow__dot";

  const main = document.createElement("div");
  main.className = "runrow__main";
  const title = document.createElement("div");
  title.className = "runrow__title";
  title.textContent = runTitle(run);
  title.title = runTitle(run);
  const meta = document.createElement("div");
  meta.className = "runrow__meta";
  const bits = [
    RUN_STATUS_TEXT[run.status] || run.status,
    `${fmtInt(run.count || 0)} businesses`,
    relTime(run.created_at),
  ];
  if (run.queries_total > 1) bits.splice(1, 0, `${fmtInt(run.queries_done)}/${fmtInt(run.queries_total)} queries`);
  bits.forEach((b, i) => {
    const s = document.createElement("span");
    if (i === 0) s.className = "hot";
    s.textContent = b;
    meta.appendChild(s);
  });
  main.append(title, meta);

  const actions = document.createElement("div");
  actions.className = "runrow__actions";

  const open = document.createElement("button");
  open.className = "ghostbtn"; open.type = "button"; open.textContent = "open";
  open.addEventListener("click", () => openRun(run.job_id));
  actions.appendChild(open);

  if (run.status === "running") {
    const watch = document.createElement("button");
    watch.className = "ghostbtn ghostbtn--accent"; watch.type = "button"; watch.textContent = "watch";
    watch.addEventListener("click", () => attachToRun(run.job_id));
    actions.appendChild(watch);
  } else if (run.resumable) {
    const res = document.createElement("button");
    res.className = "ghostbtn ghostbtn--accent"; res.type = "button"; res.textContent = "resume";
    res.addEventListener("click", () => resumeRun(run.job_id, res));
    actions.appendChild(res);
  }

  ["csv", "xlsx", "json"].forEach((fmt) => {
    const b = document.createElement("button");
    b.className = "ghostbtn"; b.type = "button"; b.textContent = fmt;
    b.addEventListener("click", () => { window.location.href = `/api/jobs/${run.job_id}/export?format=${fmt}`; });
    actions.appendChild(b);
  });

  const del = document.createElement("button");
  del.className = "ghostbtn"; del.type = "button"; del.textContent = "delete";
  del.addEventListener("click", async () => {
    if (!confirm(`Delete this run and its ${fmtInt(run.count || 0)} businesses? This cannot be undone.`)) return;
    try {
      const r = await fetch(`/api/jobs/${run.job_id}`, { method: "DELETE" });
      const d = await r.json();
      if (!r.ok) throw new Error(d.detail || "could not delete");
      toast(`deleted run — ${fmtInt(d.results_removed)} businesses removed`, "info");
      loadRuns();
    } catch (e) {
      toast(e.message || "delete failed", "error");
    }
  });
  actions.appendChild(del);

  row.append(dot, main, actions);
  return row;
}

// Load a stored run's data into the results view (read straight from SQLite).
async function openRun(jobId) {
  try {
    const r = await fetch(`/api/jobs/${jobId}`);
    const snap = await r.json();
    if (!r.ok) throw new Error(snap.detail || "could not open run");
    resetRun();
    state.jobId = jobId;
    el.run.removeAttribute("hidden");
    el.cancelBtn.setAttribute("hidden", "");
    el.newBtn.removeAttribute("hidden");
    applySnapshot(snap);
    if (snap.count) el.exportbar.removeAttribute("hidden");
    el.run.scrollIntoView({ behavior: "smooth", block: "start" });
  } catch (e) {
    toast(e.message || "could not open run", "error");
  }
}

async function resumeRun(jobId, btn) {
  if (btn) { btn.disabled = true; btn.textContent = "resuming…"; }
  try {
    const r = await fetch(`/api/jobs/${jobId}/resume`, { method: "POST" });
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || "could not resume");
    toast("resumed — continuing where it stopped", "info");
    attachToRun(jobId);
  } catch (e) {
    toast(e.message || "resume failed", "error");
    if (btn) { btn.disabled = false; btn.textContent = "resume"; }
  }
}

// Attach the live view to an already-running job (after resume, or on reload).
function attachToRun(jobId) {
  resetRun();
  state.jobId = jobId;
  state.active = true;
  el.run.removeAttribute("hidden");
  el.cancelBtn.removeAttribute("hidden");
  el.newBtn.setAttribute("hidden", "");
  el.scrapeBtn.disabled = true;
  el.batchBtn.disabled = true;
  startTimer();
  openStream(jobId);
  el.run.scrollIntoView({ behavior: "smooth", block: "start" });
}

const MAX_BATCH_QUERIES = 5000;

// Queries are one per line, but commas still work for short lists.
function parseQueries(raw) {
  const seen = new Set();
  const out = [];
  for (const part of (raw || "").split(/[\n,]+/)) {
    const q = part.trim();
    if (!q) continue;
    const k = q.toLowerCase();
    if (seen.has(k)) continue;
    seen.add(k);
    out.push(q);
  }
  return out;
}

function parseProxies(raw) {
  return (raw || "").split(/[\n,]+/).map((p) => p.trim()).filter(Boolean);
}

// Rough wall-clock estimate: queries split across workers, each query costing
// its scrape time plus the pacing gap.
function estimateRuntime(nq, workers) {
  const n = maxResultsValue();
  const perQuerySec = n === 0 ? 150 : 90 + (n > 60 ? 30 : 0);  // unlimited runs longer
  const pacingSec = 30;
  const secs = Math.ceil(nq / workers) * (perQuerySec + pacingSec);
  const h = Math.floor(secs / 3600), m = Math.round((secs % 3600) / 60);
  return h ? `~${h}h ${m}m` : `~${m}m`;
}

function updateBatchValidity() {
  const queries = parseQueries(el.batchQueries.value);
  const proxies = parseProxies(el.batchProxies.value);
  const nq = queries.length, np = proxies.length;
  const workers = Math.max(1, Math.min(np, nq));

  let html = `<b>${nq}</b> quer${nq === 1 ? "y" : "ies"} · <b>${np}</b> prox${np === 1 ? "y" : "ies"}`;
  let valid = false;
  if (nq === 0) {
    html += ` · <span class="warn">add queries to begin</span>`;
  } else if (nq > MAX_BATCH_QUERIES) {
    html += ` · <span class="warn">max ${fmtInt(MAX_BATCH_QUERIES)} queries</span>`;
  } else if (np === 0) {
    html += ` · <span class="warn">add at least one proxy</span>`;
  } else {
    const perProxy = Math.ceil(nq / workers);
    html += ` · <b>${workers}</b> worker${workers === 1 ? "" : "s"}`
         +  ` · ~${fmtInt(perProxy)}/proxy · <span class="ok-tick">${estimateRuntime(nq, workers)}</span>`;
    valid = true;
  }
  el.batchCount.innerHTML = html;
  state.batchValid = valid;
  el.batchBtn.disabled = !valid || state.active;
  return { queries, proxies };
}

el.batchQueries.addEventListener("input", updateBatchValidity);
el.batchProxies.addEventListener("input", updateBatchValidity);

/* ── run lifecycle ────────────────────────────────────────────────────────── */

function resetRun() {
  if (state.es) { state.es.close(); state.es = null; }
  if (state.timer) { clearInterval(state.timer); state.timer = null; }
  if (state.terminalPoll) { clearInterval(state.terminalPoll); state.terminalPoll = null; }
  state.seen.clear();
  state.count = 0;
  state.showAll = false;
  state.enriching = false;
  state.workers.clear();
  el.resultsBody.innerHTML = "";
  el.activityBody.innerHTML = "";
  el.queryStrip.innerHTML = "";
  el.queryStrip.setAttribute("hidden", "");
  el.stats.setAttribute("hidden", "");
  el.exportbar.setAttribute("hidden", "");
  el.tableCard.setAttribute("hidden", "");
  el.emptyState.setAttribute("hidden", "");
  el.newBtn.setAttribute("hidden", "");
  el.cancelBtn.removeAttribute("hidden");
  el.phasePill.className = "phase";
  el.progress.classList.add("indeterminate");
  el.progressFill.style.width = "0%";
  el.cFound.textContent = "0";
  el.cExtracted.textContent = "0";
  el.cSaved.textContent = "0";
  el.cTarget.textContent = "0";
}

function startTimer() {
  state.startedAt = Date.now();
  el.runTimer.textContent = "0.0s";
  state.timer = setInterval(() => {
    el.runTimer.textContent = ((Date.now() - state.startedAt) / 1000).toFixed(1) + "s";
  }, 100);
}

function stopTimer() {
  if (state.timer) { clearInterval(state.timer); state.timer = null; }
}

async function startJob(endpoint, payload, label, isBatch) {
  resetRun();
  state.isBatch = isBatch;
  el.resultsTable.classList.toggle("is-batch", isBatch);
  el.run.removeAttribute("hidden");
  el.runQuery.textContent = label;
  state.active = true;
  el.scrapeBtn.disabled = true;
  el.batchBtn.disabled = true;
  if (isBatch) el.batchBtn.textContent = "running";
  else el.scrapeBtn.textContent = "scraping";

  let data;
  try {
    const r = await fetch(endpoint, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    data = await r.json();
    if (!r.ok) {
      const detail = Array.isArray(data.detail)
        ? data.detail.map((d) => d.msg).join("; ")
        : data.detail || "could not start the scrape";
      throw new Error(detail);
    }
  } catch (e) {
    finishActive();
    toast(e.message || "request failed", "error");
    return;
  }

  state.jobId = data.job_id;
  startTimer();
  el.run.scrollIntoView({ behavior: "smooth", block: "start" });
  openStream(data.job_id);
}

function openStream(jobId) {
  const es = new EventSource(`/api/jobs/${jobId}/stream`);
  state.es = es;

  es.addEventListener("snapshot", (e) => applySnapshot(JSON.parse(e.data)));
  es.addEventListener("message", (e) => handleEvent(JSON.parse(e.data)));
  es.addEventListener("end", (e) => {
    let status = null;
    try { status = JSON.parse(e.data || "{}").status; } catch (_) {}
    if (state.active && ["completed", "failed", "cancelled"].includes(status)) {
      finalize(status);
    }
    es.close();
    if (state.es === es) state.es = null;
  });
  es.addEventListener("ping", () => {});
  es.onerror = () => {
    // EventSource auto-reconnects while the job runs; only surface a problem
    // once it has clearly given up and the job is not finished.
    if (es.readyState === EventSource.CLOSED && state.active) {
      finishActive();
      toast("lost connection to the scraper", "error");
    }
  };

  // SSE is the fast path; this authoritative poll closes the small race where
  // a terminal message is lost as the stream/socket closes.
  if (state.terminalPoll) clearInterval(state.terminalPoll);
  state.terminalPoll = setInterval(async () => {
    if (!state.active || state.jobId !== jobId) return;
    try {
      const response = await fetch(`/api/jobs/${jobId}`);
      if (!response.ok) return;
      const snap = await response.json();
      if (["completed", "failed", "cancelled"].includes(snap.status)) {
        applySnapshot(snap);
      }
    } catch (_) {
      // The SSE reconnect/error path remains responsible for connectivity UI.
    }
  }, 5000);
}

/* ── snapshot / event handling ────────────────────────────────────────────── */

function applySnapshot(snap) {
  state.isBatch = !!snap.is_batch;
  el.resultsTable.classList.toggle("is-batch", state.isBatch);
  if (state.isBatch) {
    el.runQuery.textContent = `${fmtInt(snap.queries_total || 0)} queries`;
    el.cQueriesWrap.removeAttribute("hidden");
  }

  el.cTarget.textContent = fmtInt(snap.target);
  // Rebuild from the authoritative snapshot (covers reconnects). Results are
  // capped server-side, so number the rows from the true running total.
  state.seen.clear();
  el.resultsBody.innerHTML = "";
  el.activityBody.innerHTML = "";
  const rows = snap.results || [];
  state.count = snap.count || rows.length;
  const startIdx = state.count - rows.length + 1;
  rows.forEach((r, i) => addBusiness(r, startIdx + i));
  (snap.log || []).forEach(addLogLine);
  updateCounters(snap);
  updatePhase(snap.phase);

  if (["completed", "failed", "cancelled"].includes(snap.status)) {
    finalize(snap.status, snap.error);
  }
}

function handleEvent(ev) {
  updateCounters(ev);
  if (ev.phase) updatePhase(ev.phase);
  if (ev.phase === "enriching") state.enriching = true;
  updateWorker(ev);

  switch (ev.type) {
    case "item":
      if (ev.business && ev.status === "added") {
        // The query rides on the event, not inside the business payload — merge
        // it so live batch rows populate the query column like snapshot rows do.
        addBusiness(ev.query ? { ...ev.business, query: ev.query } : ev.business);
      }
      break;
    case "phase":
      if (ev.message) addLogLine({ ts: Date.now() / 1000, level: "info", message: ev.message });
      break;
    case "log":
      addLogLine({ ts: Date.now() / 1000, level: ev.level, message: ev.message });
      break;
    case "query_done":
      if (ev.message) addLogLine({ ts: Date.now() / 1000, level: "info", message: ev.message });
      break;
    case "done":
      finalize("completed");
      break;
    case "error":
      finalize("failed", ev.message);
      break;
    case "cancelled":
      finalize("cancelled");
      break;
  }
}

function updateCounters(o) {
  if (typeof o.found === "number") el.cFound.textContent = fmtInt(o.found);
  if (typeof o.extracted === "number") el.cExtracted.textContent = fmtInt(o.extracted);
  if (typeof o.count === "number") el.cSaved.textContent = fmtInt(o.count);
  if (typeof o.target === "number" && o.target > 0) el.cTarget.textContent = fmtInt(o.target);

  refreshStats(o.stats);

  const target = Number(o.target) || 0;
  const extracted = Number(o.extracted) || 0;

  // On a batch the meaningful progress is queries completed, not listings.
  if (state.isBatch) {
    const qd = Number(o.queries_done) || 0;
    const qt = Number(o.queries_total) || 0;
    if (qt > 0) {
      el.cQueries.textContent = `${fmtInt(qd)}/${fmtInt(qt)}`;
      el.cQueriesWrap.removeAttribute("hidden");
      el.progress.classList.remove("indeterminate");
      el.progressFill.style.width = Math.min(100, (qd / qt) * 100) + "%";
    } else {
      el.progress.classList.add("indeterminate");
    }
    return;
  }

  if (o.phase === "extracting" && target > 0) {
    el.progress.classList.remove("indeterminate");
    el.progressFill.style.width = Math.min(100, (extracted / target) * 100) + "%";
  } else if (INDETERMINATE_PHASES.has(o.phase)) {
    el.progress.classList.add("indeterminate");
  }
}

function updatePhase(phase) {
  if (!phase) return;
  // For a batch the per-query phases would fight over the pill, so pin it —
  // but a terminal phase always wins, or the pill reads "scraping" forever.
  const p = state.isBatch && !TERMINAL_PHASES.has(phase) ? "scraping" : phase;
  el.phaseLabel.textContent = PHASE_TEXT[p] || p;
}

/* ── per-worker chips (batch) ─────────────────────────────────────────────── */
// One chip per proxy/worker — bounded by the pool size, unlike per-query chips
// which would be 1000 nodes on a large run.

function updateWorker(ev) {
  if (ev.worker == null) return;
  let w = state.workers.get(ev.worker);
  if (!w) {
    const chip = document.createElement("span");
    chip.className = "qchip running";
    const dot = document.createElement("span"); dot.className = "qdot";
    const tag = document.createElement("span"); tag.className = "qchip__w"; tag.textContent = `w${ev.worker}`;
    const label = document.createElement("span"); label.className = "qchip__q";
    const num = document.createElement("span"); num.className = "qchip__n"; num.textContent = "0";
    chip.append(dot, tag, label, num);
    el.queryStrip.appendChild(chip);
    el.queryStrip.removeAttribute("hidden");
    w = { el: chip, label, num, count: 0 };
    state.workers.set(ev.worker, w);
  }
  if (ev.query) {
    w.label.textContent = ev.query;
    w.label.title = ev.query;
  }
  if (ev.type === "item" && ev.status === "added") {
    w.count += 1;
    w.num.textContent = String(w.count);
  }
}

function retireWorkers() {
  for (const w of state.workers.values()) w.el.className = "qchip done";
}

/* ── results rendering ────────────────────────────────────────────────────── */

function dedupKey(b) {
  return (b.url && b.url.split("?")[0]) || `${b.name}|${b.address}`;
}

function addBusiness(b, forcedIdx) {
  const key = dedupKey(b);
  if (state.seen.has(key)) return;
  state.seen.add(key);

  const idx = forcedIdx != null ? forcedIdx : ++state.count;

  const tr = document.createElement("tr");
  tr.className = "enter";

  // index
  tr.appendChild(td("cell-idx cell-muted", String(idx)));

  // query (batch only — hidden by CSS in single mode)
  const qCell = document.createElement("td");
  qCell.className = "col-q";
  qCell.textContent = b.query || "";
  qCell.title = b.query || "";
  tr.appendChild(qCell);

  // name + status
  const nameCell = document.createElement("td");
  const name = document.createElement("div");
  name.className = "cell-name";
  name.textContent = b.name || "—";
  nameCell.appendChild(name);
  if (b.status) {
    const sub = document.createElement("div");
    sub.className = "cell-sub";
    sub.textContent = b.status;
    nameCell.appendChild(sub);
  }
  tr.appendChild(nameCell);

  // category
  tr.appendChild(td("cell-muted", b.category || "—", b.category ? "" : "dash"));

  // rating
  const ratingCell = document.createElement("td");
  ratingCell.className = "num";
  if (b.rating != null) {
    const r = document.createElement("span");
    r.className = "cell-rating";
    r.textContent = Number(b.rating).toFixed(1);
    const star = document.createElement("span");
    star.className = "star";
    star.textContent = "★";
    r.appendChild(star);
    ratingCell.appendChild(r);
  } else {
    ratingCell.appendChild(dash());
  }
  tr.appendChild(ratingCell);

  // reviews
  const revCell = document.createElement("td");
  revCell.className = "num cell-mono";
  revCell.textContent = b.reviews != null ? fmtInt(b.reviews) : "";
  if (b.reviews == null) revCell.appendChild(dash());
  tr.appendChild(revCell);

  // phone
  const phoneCell = document.createElement("td");
  phoneCell.className = "cell-mono";
  if (b.phone) phoneCell.textContent = b.phone;
  else phoneCell.appendChild(dash());
  tr.appendChild(phoneCell);

  // website
  const webCell = document.createElement("td");
  webCell.className = "cell-web";
  const url = safeUrl(b.website);
  if (url) {
    const a = document.createElement("a");
    a.className = "cell-link";
    a.href = url;
    a.target = "_blank";
    a.rel = "noopener nofollow";
    a.textContent = hostOf(url);
    webCell.appendChild(a);
  } else {
    webCell.appendChild(dash());
  }
  tr.appendChild(webCell);

  // email (populated by enrichment; a mailto link, titled with the full set)
  const emailCell = document.createElement("td");
  emailCell.className = "cell-web";
  if (b.email) {
    const a = document.createElement("a");
    a.className = "cell-link";
    a.href = "mailto:" + b.email;
    a.textContent = b.email;
    if (b.emails_all && b.emails_all.indexOf(",") !== -1) a.title = b.emails_all.replace(/,/g, ", ");
    emailCell.appendChild(a);
  } else {
    emailCell.appendChild(dash());
  }
  tr.appendChild(emailCell);

  // address
  tr.appendChild(td("cell-addr", b.address || "", b.address ? "" : "dash"));

  el.resultsBody.appendChild(tr);
  trimRows();

  el.tableCard.removeAttribute("hidden");
  el.emptyState.setAttribute("hidden", "");
}

function trimRows() {
  if (state.showAll) return;  // user asked for everything; stop trimming
  const body = el.resultsBody;
  while (body.children.length > MAX_RENDERED_ROWS) body.removeChild(body.firstChild);
  if (state.count > MAX_RENDERED_ROWS) {
    el.tableNote.innerHTML = "";
    const txt = document.createElement("span");
    txt.textContent = `showing the latest ${fmtInt(MAX_RENDERED_ROWS)} of ${fmtInt(state.count)} · `;
    const btn = document.createElement("button");
    btn.className = "ghostbtn ghostbtn--sm";
    btn.type = "button";
    btn.textContent = `show all ${fmtInt(state.count)}`;
    btn.addEventListener("click", () => showAllRows(btn));
    el.tableNote.append(txt, btn);
    el.tableNote.removeAttribute("hidden");
  }
}

// Pull the complete result set straight from SQLite and render it. Rendering
// tens of thousands of rows is genuinely heavy, so it stays opt-in.
async function showAllRows(btn) {
  if (!state.jobId) return;
  if (btn) { btn.disabled = true; btn.textContent = "loading…"; }
  try {
    const r = await fetch(`/api/jobs/${state.jobId}/results?limit=0`);
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || "could not load results");
    state.showAll = true;
    state.seen.clear();
    state.count = 0;
    el.resultsBody.innerHTML = "";
    (d.results || []).forEach((b) => addBusiness(b));
    el.tableNote.textContent = `showing all ${fmtInt(d.count)}`;
  } catch (e) {
    toast(e.message || "could not load all results", "error");
    if (btn) { btn.disabled = false; btn.textContent = "show all"; }
  }
}

function td(cls, text, emptyCls) {
  const cell = document.createElement("td");
  cell.className = cls;
  if (text) cell.textContent = text;
  else if (emptyCls) cell.appendChild(dash());
  return cell;
}

function dash() {
  const s = document.createElement("span");
  s.className = "dash";
  s.textContent = "—";
  return s;
}

// Aggregates come from the server so the client never needs the full result
// set — essential once a run produces tens of thousands of rows.
function refreshStats(stats) {
  if (!stats || !stats.total) return;
  el.sTotal.textContent = fmtInt(stats.total);
  el.sPhone.textContent = fmtInt(stats.with_phone || 0);
  el.sSite.textContent = fmtInt(stats.with_website || 0);
  el.sEmail.textContent = fmtInt(stats.with_email || 0);
  el.sRating.textContent = stats.avg_rating != null ? stats.avg_rating : "—";
  el.stats.removeAttribute("hidden");
}

/* ── activity log ─────────────────────────────────────────────────────────── */

function addLogLine(entry) {
  const line = document.createElement("div");
  line.className = "logline " + (entry.level || "info");
  const t = new Date((entry.ts || Date.now() / 1000) * 1000);
  const stamp = t.toLocaleTimeString("en-GB", { hour12: false });

  const lt = document.createElement("span");
  lt.className = "lt";
  lt.textContent = stamp;
  const lm = document.createElement("span");
  lm.className = "lm";
  lm.textContent = entry.message || "";
  line.append(lt, lm);

  el.activityBody.appendChild(line);
  el.activityBody.scrollTop = el.activityBody.scrollHeight;
}

/* ── finalize ─────────────────────────────────────────────────────────────── */

function finalize(status, error) {
  if (!state.active) return;
  finishActive();
  retireWorkers();

  el.phasePill.classList.add(status === "completed" ? "done" : "failed");
  updatePhase(status === "completed" ? "done" : status);
  el.progress.classList.remove("indeterminate");

  if (status === "completed") {
    el.progressFill.style.width = "100%";
    if (state.count) {
      el.exportbar.removeAttribute("hidden");
    } else {
      el.emptyState.removeAttribute("hidden");
    }
    // An enrichment pass just wrote emails onto existing rows — re-pull so the
    // email column and stat reflect the database rather than the stale table.
    if (state.enriching) {
      state.enriching = false;
      reloadResults();
    }
  } else if (status === "failed") {
    toast(error || "the scrape failed", "error");
    if (state.count) el.exportbar.removeAttribute("hidden");
  } else if (status === "cancelled") {
    toast("scrape cancelled", "info");
    if (state.count) el.exportbar.removeAttribute("hidden");
  }
}

function finishActive() {
  state.active = false;
  stopTimer();
  if (state.terminalPoll) { clearInterval(state.terminalPoll); state.terminalPoll = null; }
  el.scrapeBtn.disabled = false;
  el.scrapeBtn.textContent = "scrape";
  el.batchBtn.textContent = "run batch";
  el.batchBtn.disabled = !state.batchValid;
  el.cancelBtn.setAttribute("hidden", "");
  el.newBtn.removeAttribute("hidden");
  resetEnrichBtn();
  if (state.es) { state.es.close(); state.es = null; }
}

function resetEnrichBtn() {
  if (!el.enrichBtn) return;
  el.enrichBtn.disabled = false;
  const lbl = el.enrichBtn.querySelector(".btnlabel");
  if (lbl) lbl.textContent = "find emails";
}

// Re-render the results table from the database — used after an enrichment pass
// so the email column fills in. Honours the "show all" toggle.
async function reloadResults() {
  if (!state.jobId) return;
  try {
    let rows;
    if (state.showAll) {
      const r = await fetch(`/api/jobs/${state.jobId}/results?limit=0`);
      const d = await r.json();
      if (!r.ok) return;
      rows = d.results || [];
    } else {
      const r = await fetch(`/api/jobs/${state.jobId}`);
      const snap = await r.json();
      if (!r.ok) return;
      rows = snap.results || [];
    }
    state.seen.clear();
    state.count = 0;
    el.resultsBody.innerHTML = "";
    rows.forEach((b) => addBusiness(b));
  } catch {
    /* leave the existing table in place on any failure */
  }
}

/* ── actions ──────────────────────────────────────────────────────────────── */

function commonOptions() {
  const o = {
    max_results: maxResultsValue(),  // 0 = unlimited
    zoom: Number(el.zoom.value),
    lang: el.lang.value,
    headless: el.headless.checked,
    enrich_emails: el.enrichEmails.checked,
  };
  const center = el.center.value.trim();
  if (center) o.center = center;
  return o;
}

el.form.addEventListener("submit", (e) => {
  e.preventDefault();
  const query = el.query.value.trim();
  if (!query) { toast("enter a search first", "error"); return; }

  const payload = { query, ...commonOptions() };
  const proxy = el.proxy.value.trim();
  if (proxy) payload.proxy = proxy;

  startJob("/api/scrape", payload, query, false);
});

el.batchBtn.addEventListener("click", () => {
  const { queries, proxies } = updateBatchValidity();
  if (!state.batchValid) { toast("add at least one proxy per query", "error"); return; }
  const payload = { queries, proxies, ...commonOptions() };
  startJob("/api/scrape/batch", payload, `${queries.length} queries`, true);
});

el.cancelBtn.addEventListener("click", async () => {
  if (!state.jobId) return;
  el.cancelBtn.textContent = "cancelling";
  try {
    await fetch(`/api/jobs/${state.jobId}/cancel`, { method: "POST" });
  } catch {
    toast("could not cancel", "error");
  }
});

el.newBtn.addEventListener("click", () => {
  el.run.setAttribute("hidden", "");
  if (state.mode === "batch") {
    el.batchQueries.focus();
  } else {
    el.query.focus();
    el.query.select();
  }
  window.scrollTo({ top: 0, behavior: "smooth" });
});

el.exportbar.addEventListener("click", (e) => {
  const btn = e.target.closest("[data-fmt]");
  if (!btn || !state.jobId) return;
  window.location.href = `/api/jobs/${state.jobId}/export?format=${btn.dataset.fmt}`;
});

el.saveBtn.addEventListener("click", async () => {
  if (!state.jobId) return;
  const label = el.saveBtn.querySelector(".btnlabel");
  const original = label ? label.textContent : "";
  el.saveBtn.disabled = true;
  if (label) label.textContent = "saving…";
  try {
    const r = await fetch(`/api/jobs/${state.jobId}/save`, { method: "POST" });
    const data = await r.json();
    if (!r.ok) throw new Error(data.detail || "could not save");
    const exts = (data.saved || []).map((p) => p.split(".").pop()).join(" · ");
    toast(`saved ${fmtInt(data.count)} to ${data.dir}/ — ${data.basename} (${exts})`, "info", 6000);
  } catch (e) {
    toast(e.message || "save failed", "error");
  } finally {
    el.saveBtn.disabled = false;
    if (label) label.textContent = original;
  }
});

// Kick off (or re-run) email enrichment on the current job, then stream its
// progress over the same SSE channel without disturbing the rendered table.
el.enrichBtn.addEventListener("click", async () => {
  if (!state.jobId || state.active) return;
  const label = el.enrichBtn.querySelector(".btnlabel");
  el.enrichBtn.disabled = true;
  if (label) label.textContent = "finding emails…";
  try {
    const r = await fetch(`/api/jobs/${state.jobId}/enrich`, { method: "POST" });
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || "could not start email enrichment");
    state.active = true;
    state.enriching = true;
    el.emptyState.setAttribute("hidden", "");
    el.newBtn.setAttribute("hidden", "");
    el.cancelBtn.removeAttribute("hidden");
    startTimer();
    openStream(state.jobId);
  } catch (e) {
    toast(e.message || "could not start email enrichment", "error");
    resetEnrichBtn();
  }
});

/* ── boot ─────────────────────────────────────────────────────────────────── */

async function boot() {
  checkHealth();
  setInterval(checkHealth, 20000);
  syncLimitHint();

  // If a run is already in flight (page reload, or the server kept working),
  // reattach to it instead of showing an empty screen.
  try {
    const r = await fetch("/api/jobs");
    const runs = (await r.json()).jobs || [];
    const live = runs.find((j) => j.status === "running");
    if (live) {
      toast("reattached to a run already in progress", "info");
      attachToRun(live.job_id);
      return;
    }
    const resumable = runs.filter((j) => j.resumable);
    if (resumable.length) {
      toast(`${resumable.length} interrupted run${resumable.length === 1 ? "" : "s"} can be resumed — see the runs tab`, "info", 8000);
    }
  } catch { /* server not up yet; health check will report it */ }

  el.query.focus();
}

boot();
