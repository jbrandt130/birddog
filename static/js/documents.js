// Documents tab: curate Documents records (templates/index.html #nav-documents).
// Server routes: GET /documents (list page), GET /documents/<id> (detail),
// POST /documents (edits + actions), GET/POST /documents/preferences.
// Workflow rules live in birddog/documents.py; the server sends each row's
// allowed actions and the user's visible process codes, and re-checks every
// change. An action's comment appends a stamped line; the comments field
// itself is curated like any other (issue #180).

(function () {
"use strict";

// ---------- schema options (Documents multi-selects, as stored) ----------
const DOC_TYPES = ["Vitals", "Residence & Identity", "Persecution", "Military", "Taxes & Voting", "Legal & Land",
                   "Police", "Education", "Organizations", "Indexes", "Bibliographical", "Other"];
const DOC_STRUCTURES = ["Template", "Narrative"];
const DOC_SCOPES = ["Individual", "Group"];
const LANGUAGES = ["Czech", "English", "French", "German", "Hebrew", "Hungarian", "Latin", "Polish", "Romanian",
                   "Russian", "Slovak", "Yiddish", "Ukrainian"];
const MULTI = {doc_type: DOC_TYPES, doc_structure: DOC_STRUCTURES, doc_scope: DOC_SCOPES, language: LANGUAGES};
const CURATED = ["doc_type", "doc_structure", "doc_scope", "language", "filename", "index_process_type", "comments"];

const PROCESS_CODES = {
  new:       {stage: "entry", d: "Entry level: newly imported; awaiting initial review"},
  duplicate: {stage: "entry", d: "Entry level or end state: already retained elsewhere"},
  check:     {stage: "mid",   d: "Midstream: basic check of automatic data (type/scope/location/etc.)"},
  postpone:  {stage: "mid",   d: "Midstream: check later on (stays in checking process, but not as important)"},
  review:    {stage: "mid",   d: "Midstream: requires skilled language/content review"},
  escalate:  {stage: "mid",   d: "Midstream: requires specialized review"},
  reject:    {stage: "off",   d: "End state: no Jewish content"},
  defer:     {stage: "off",   d: "End state: defer indefinitely; mark for check in distant future"},
  save:      {stage: "end",   d: "End state: save to server"},
};
// save_status of a "save" document (the uploader sets complete/error/collision)
const SAVE_STATUSES = {
  pending:   "Marked for save; waiting to be scheduled",
  scheduled: "Scheduled; the uploader will save it",
  error:     "The upload failed and needs attention",
  collision: "A file with this name already exists on the server",
  complete:  "Saved to the server",
};
const INDEX_PROCESS_TEXT = {externally_indexed: "Indexed Externally", internally_indexed: "Indexed Internally", not_indexed: "Not Indexed"};
const LOCATION_STATUS_TEXT = {pending: "Not yet inferred", none: "None found", failed: "Inference failed"};

// optional grid columns (label is fixed); w = default width in px
const COLUMN_DEFS = [
  {key: "process_code",       title: "Process code", w: 110},
  {key: "page_native_description", title: "Page native description", cls: "dt-wrap", w: 300},
  {key: "page_description",   title: "Page description",   cls: "dt-wrap", w: 300},
  {key: "native_description", title: "Native description", cls: "dt-wrap", w: 300},
  {key: "description",        title: "Description",        cls: "dt-wrap", w: 300},
  {key: "years",              title: "Years", w: 90},
  {key: "page_count",         title: "Pages", num: true, w: 70},
  {key: "byte_size",          title: "Size",  num: true, w: 80},
  {key: "doc_type",           title: "Doc type",  cls: "dt-tags", w: 180},
  {key: "doc_structure",      title: "Structure", cls: "dt-tags", w: 120},
  {key: "doc_scope",          title: "Scope",     cls: "dt-tags", w: 110},
  {key: "language",           title: "Language",  cls: "dt-tags", w: 130},
  {key: "filename",           title: "File name", w: 190},
  {key: "save_status",        title: "Save status", w: 110},
  {key: "index_process_type", title: "Indexing", w: 140},
  {key: "anomaly_comment",    title: "Anomaly comment", clip: true, w: 200},
  {key: "comments",           title: "Comments",  clip: true, w: 200},
  {key: "last_updated",       title: "Last Updated", w: 140},
];
const FIXED_COLS = [{key: "_sel", w: 34}, {key: "label", title: "Label", w: 190}];
const DEFAULT_COLUMNS = ["page_native_description", "page_description", "years", "page_count", "byte_size", "doc_type", "last_updated"];
const MIN_COL_W = 50;
// process-code filter: "*" is an explicit "any", null is "not chosen yet"
// (the first visit then lands on the first code the user can see)
const ANY_CODE = "*";
const anyCode = () => prefs.pcFilter === ANY_CODE;
const THUMB_WIDTHS = [120, 250, 330, 500, 960, 1280, 1920];   // standard Wikimedia widths

// ---------- state ----------
const prefs = {           // saved per user (Birddog Users.doc_preferences)
  columns: [...DEFAULT_COLUMNS],
  colWidths: {},
  sort: {key: "label", dir: 1},
  pageSize: 50,
  prefix: "",
  pcFilter: null,
  anomalyOnly: false,
  saveFilter: null,       // save_status filter when the process code is save; null = any, "" = blank
  docTypeFilter: null,    // one doc_type option; null = any
};
const state = {
  started: false,
  codes: [],              // process codes this user can see ("" = blank)
  seesAnomalies: false,
  stageActions: [],       // stages this privilege can ever reach (server-sent)
  rows: [],               // current page
  total: null,
  cursors: [null],        // cursors[i] fetches page i
  page: 0,
  nextCursor: null,
  loading: false,
  loadError: "",          // why the last load failed (shown in place of the list)
  slow: false,            // the current load is taking a while
  known: new Map(),       // id -> latest row seen (pending edits can span pages)
  selected: new Set(),
  focus: null,
  pending: new Map(),     // id -> {field: value}
  batch: null,
  detail: new Map(),      // id -> GET /documents/<id> result (locations, owning pages)
};

// ---------- helpers ----------
const $ = id => document.getElementById(id);
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
const same = (a, b) => Array.isArray(a) || Array.isArray(b)
  ? [...(a || [])].sort().join("|") === [...(b || [])].sort().join("|")
  : (a ?? "") === (b ?? "");
const cap = t => t.charAt(0).toUpperCase() + t.slice(1);
const codeName = c => c || "(blank)";
function fmtBytes(n) {
  if (!n) return "";
  const u = ["B", "KB", "MB", "GB"]; let i = 0;
  while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return n.toFixed(i ? 1 : 0) + " " + u[i];
}
const fmtTime = t => t ? String(t).replace("T", " ").slice(0, 16) : "";
function eff(d, f) { const p = state.pending.get(d.id); return p && f in p ? p[f] : d[f]; }
function pcBadge(code) {
  if (!code) return `<span class="badge dt-pc dt-pc-blank">blank</span>`;
  const st = (PROCESS_CODES[code] || {}).stage || "off";
  return `<span class="badge dt-pc dt-pc-${st}">${esc(code)}</span>`;
}
function setField(d, f, v) {
  const p = {...(state.pending.get(d.id) || {})};
  if (same(v, d[f])) delete p[f]; else p[f] = Array.isArray(v) ? [...v] : v;
  Object.keys(p).length ? state.pending.set(d.id, p) : state.pending.delete(d.id);
}
const docById = id => state.known.get(id);
// some documents (e.g. new finding aids) have no label yet: show the file name
const docName = d => d.label || (d.commons_file || (d.title || "").replace(/^[^:]*:/, "") || `#${d.id}`).replace(/_/g, " ");
const docNameHtml = d => d.label ? esc(d.label) : `<span class="fst-italic text-body-secondary" title="No label yet">${esc(docName(d))}</span>`;
const currentUser = () => { try { return JSON.parse($("user-data").dataset.user) || {}; } catch (e) { return {}; } };

function toast(msg) {
  $("dt-toast-body").textContent = msg;
  bootstrap.Toast.getOrCreateInstance($("dt-toast"), {delay: 3000}).show();
}
function showError(msg) {
  $("dt-error").textContent = msg || "";
  $("dt-error").classList.toggle("d-none", !msg);
}

async function api(method, url, body) {
  const opts = {method, headers: {}};
  if (body !== undefined) { opts.headers["Content-Type"] = "application/json"; opts.body = JSON.stringify(body); }
  const resp = await fetch(url, opts);
  let data = null;
  try { data = await resp.json(); } catch (e) { /* empty body */ }
  if (!resp.ok) {
    const err = new Error((data && data.error) || `${resp.status} ${resp.statusText}`);
    err.status = resp.status;
    throw err;
  }
  return data;
}

// ---------- preferences ----------
let prefsTimer = null;
function savePrefs() {
  clearTimeout(prefsTimer);
  prefsTimer = setTimeout(() => api("POST", "/documents/preferences", prefs).catch(e => console.warn("documents prefs:", e)), 800);
}
async function loadPrefs() {
  try {
    const saved = await api("GET", "/documents/preferences");
    if (saved && typeof saved === "object") {
      for (const k of Object.keys(prefs)) if (k in saved) prefs[k] = saved[k];
      prefs.columns = (prefs.columns || []).filter(k => COLUMN_DEFS.some(c => c.key === k));
      if (![25, 50, 100].includes(+prefs.pageSize)) prefs.pageSize = 50;
    }
  } catch (e) { console.warn("documents prefs:", e); }
}

// ---------- loading ----------
function filterParams() {
  const q = new URLSearchParams();
  // absent: every code the user can see, which is what "any" asks for
  if (prefs.pcFilter !== null && prefs.pcFilter !== undefined && !anyCode())
    q.set("process_code", prefs.pcFilter === "" ? "(blank)" : prefs.pcFilter);
  const prefix = normPrefix();
  if (prefix) q.set("prefix", prefix);
  if (prefs.anomalyOnly && state.seesAnomalies) q.set("anomalies", "1");
  if (prefs.pcFilter === "save" && prefs.saveFilter !== null && prefs.saveFilter !== undefined)
    q.set("save_status", prefs.saveFilter === "" ? "(blank)" : prefs.saveFilter);
  if (prefs.docTypeFilter) q.set("doc_type", prefs.docTypeFilter);
  q.set("sort", prefs.sort.key);
  q.set("dir", prefs.sort.dir > 0 ? "asc" : "desc");
  q.set("limit", prefs.pageSize);
  return q;
}
const normPrefix = () => (prefs.prefix || "").trim().replace(/^\/+|\/+$/g, "");

let loadSeq = 0;
let slowTimer = null;
// load page `page` (cursors[page] must be known); withTotal re-counts
async function loadPage(page, {withTotal = false, focus = "keep"} = {}) {
  const seq = ++loadSeq;
  state.loading = true;
  state.loadError = "";
  state.slow = false;
  clearTimeout(slowTimer);
  slowTimer = setTimeout(() => { if (seq === loadSeq && state.loading) { state.slow = true; renderGrid(); } }, 8000);
  renderGrid();
  const q = filterParams();
  const cursor = state.cursors[page];
  if (cursor !== null && cursor !== undefined) q.set("cursor", cursor);
  if (withTotal || page === 0) q.set("total", "1");
  try {
    const data = await api("GET", "/documents?" + q.toString());
    if (seq !== loadSeq) return;            // a newer load replaced this one
    showError("");
    state.codes = data.process_codes || [];
    state.seesAnomalies = !!data.sees_anomalies;
    state.stageActions = data.stage_actions || [];
    if (prefs.pcFilter === null && state.codes.length > 1) {
      // first visit: the filter shows one process code at a time
      prefs.pcFilter = state.codes[0];
      state.loading = false;
      return reload();
    }
    state.rows = data.documents || [];
    state.rows.forEach(d => state.known.set(d.id, d));
    if (data.total !== null && data.total !== undefined) state.total = data.total;
    state.page = page;
    state.nextCursor = data.next_cursor;
    state.cursors[page + 1] = data.next_cursor;
    state.cursors.length = page + 2;
    if (focus === "first") state.focus = state.rows.length ? state.rows[0].id : null;
    else if (focus === "last") state.focus = state.rows.length ? state.rows[state.rows.length - 1].id : null;
  } catch (e) {
    if (seq !== loadSeq) return;
    // a saved filter the user can no longer see (privileges changed): the
    // server refuses it with 403; start over and take the first visible code
    if (/process code not available|anomalies are not available/.test(e.message)) {
      prefs.pcFilter = null;
      prefs.anomalyOnly = false;
      prefs.saveFilter = null;
      state.loading = false;
      return reload();
    }
    state.loadError = e.status === 503 ? "The database is unavailable right now."
      : e.status === 504 ? "The server took too long to answer. It may be busy with a database update."
      : `Couldn't load documents: ${e.message}`;
    state.rows = [];
  } finally {
    if (seq === loadSeq) { clearTimeout(slowTimer); state.loading = false; state.slow = false; render(); }
  }
}
// new filter or sort: back to the first page, recount
function reload(focus = "first") {
  state.cursors = [null];
  state.selected.clear();
  state.batch = null;
  return loadPage(0, {withTotal: true, focus});
}

// ---------- filters ----------
function renderFilters() {
  const codes = state.codes;
  const showCodes = codes.length > 1;
  $("dt-pc-label").hidden = $("dt-pc-filter").hidden = !showCodes;
  $("dt-pc-row").classList.toggle("d-none", !showCodes);
  const pcDesc = c => (PROCESS_CODES[c] || {}).d || "No process code";
  // a row of tight toggle buttons that behave as a radio group, in the
  // user's order (user, 2026-12-09); "(blank)" and anything unlisted last
  const PC_BUTTON_ORDER = ["new", "check", "save", "reject", "defer", "postpone", "review", "escalate"];
  const rank = c => { const i = PC_BUTTON_ORDER.indexOf(c); return i < 0 ? PC_BUTTON_ORDER.length + (c ? 0 : 1) : i; };
  const grp = $("dt-pc-filter");
  const opts = [[ANY_CODE, "any", "Every process code you can see"],
                ...[...codes].sort((a, b) => rank(a) - rank(b)).map(c => [c, codeName(c), pcDesc(c)])];
  grp.innerHTML = opts.map(([c, text, desc]) => {
    const id = `dt-pcf-${c === ANY_CODE ? "any" : c || "blank"}`;
    return `<input type="radio" class="btn-check" name="dt-pcf" id="${esc(id)}" value="${esc(c)}" autocomplete="off" ${prefs.pcFilter === c ? "checked" : ""}>
      <label class="btn btn-outline-primary" for="${esc(id)}" title="${esc(desc)}">${esc(text)}</label>`;
  }).join("");
  // Cancel in the unsaved-changes prompt re-renders, putting the old code back
  grp.querySelectorAll('input[name="dt-pcf"]').forEach(r => r.onchange = () =>
    guard(() => {
      prefs.pcFilter = r.value;
      // a mixed list is unreadable without the code, so show that column the
      // first time "any" is picked; the Columns dialog can drop it again
      if (anyCode() && !prefs.columns.includes("process_code")) prefs.columns = ["process_code", ...prefs.columns];
      savePrefs();
      reload();
    }, renderFilters));
  // save status: only for the save list (only doc_admin sees save documents)
  const showSave = showCodes && prefs.pcFilter === "save";
  $("dt-ss-row").classList.toggle("d-none", !showSave);
  if (showSave) {
    // tight toggle buttons acting as a radio group, like the process codes
    const ss = $("dt-ss-filter"), cur = prefs.saveFilter === null || prefs.saveFilter === undefined ? "*" : prefs.saveFilter;
    const opts = [["*", "any", "Every save status"], ...Object.entries(SAVE_STATUSES).map(([k, d]) => [k, k, d]), ["", "(blank)", "No save status (e.g. imported, already saved)"]];
    ss.innerHTML = opts.map(([v, t, d]) => {
      const id = `dt-ssf-${v === "*" ? "any" : v || "blank"}`;
      return `<input type="radio" class="btn-check" name="dt-ssf" id="${esc(id)}" value="${esc(v)}" autocomplete="off" ${cur === v ? "checked" : ""}>
        <label class="btn btn-outline-primary" for="${esc(id)}" title="${esc(d)}">${esc(t)}</label>`;
    }).join("");
    ss.querySelectorAll('input[name="dt-ssf"]').forEach(r => r.onchange = () =>
      guard(() => { prefs.saveFilter = r.value === "*" ? null : r.value; savePrefs(); reload(); }, renderFilters));
  }
  // doc type: any, or one of the options (for every user)
  if (prefs.docTypeFilter && !DOC_TYPES.includes(prefs.docTypeFilter)) prefs.docTypeFilter = null;
  const dts = $("dt-dt-filter");
  dts.innerHTML = [["*", "any"], ...DOC_TYPES.map(t => [t, t])].map(([v, t]) =>
    `<option value="${esc(v)}" ${(prefs.docTypeFilter || "*") === v ? "selected" : ""}>${esc(t)}</option>`).join("");
  dts.onchange = () => guard(() => { prefs.docTypeFilter = dts.value === "*" ? null : dts.value; savePrefs(); reload(); }, renderFilters);
  $("dt-anomaly-wrap").hidden = !state.seesAnomalies;
  $("dt-anomaly-only").checked = !!prefs.anomalyOnly;
  $("dt-filter-row").classList.remove("d-none");   // the doc type filter is for everyone
}

function matchesFilter(d) {
  // does a changed row still belong in this list? (prefix never changes)
  const code = d.process_code || "";
  if (!state.codes.includes(code)) return false;
  if (prefs.pcFilter !== null && !anyCode() && code !== prefs.pcFilter) return false;
  if (!state.seesAnomalies && d.anomaly) return false;
  if (prefs.anomalyOnly && state.seesAnomalies && !d.anomaly) return false;
  if (prefs.pcFilter === "save" && prefs.saveFilter !== null && prefs.saveFilter !== undefined
      && (d.save_status || "") !== prefs.saveFilter) return false;
  if (prefs.docTypeFilter && !(d.doc_type || []).includes(prefs.docTypeFilter)) return false;
  return true;
}

// ---------- grid ----------
const colW = c => prefs.colWidths[c.key] || c.w;
const visibleCols = () => [...FIXED_COLS, ...prefs.columns.map(k => COLUMN_DEFS.find(c => c.key === k)).filter(Boolean)];
function applyTableWidth() { $("dt-table").style.width = visibleCols().reduce((a, c) => a + colW(c), 0) + "px"; }

let justResized = false;
function renderHead() {
  const cols = visibleCols();
  $("dt-cols").innerHTML = cols.map(c => `<col data-col="${c.key}" style="width:${colW(c)}px">`).join("");
  applyTableWidth();
  $("dt-head").innerHTML = cols.map(c => {
    if (c.key === "_sel") return `<th class="dt-nosort dt-frz dt-frz-1"><input type="checkbox" class="form-check-input" id="dt-select-all" aria-label="Select all on this page"></th>`;
    const ind = prefs.sort.key === c.key ? (prefs.sort.dir > 0 ? "\u25B2" : "\u25BC") : "\u2195";
    const frz = c.key === "label" ? "dt-frz dt-frz-2" : "";
    return `<th data-sort="${c.key}" class="${c.num ? "dt-num" : ""} ${frz}" title="${esc(c.title)}">${esc(c.title)}<span class="dt-sort-ind">${ind}</span><span class="dt-rs" data-rs="${c.key}" title="Drag to resize, double-click to reset"></span></th>`;
  }).join("");
  document.querySelectorAll("#dt-head .dt-rs").forEach(h => {
    const key = h.dataset.rs, c = cols.find(x => x.key === key), colEl = document.querySelector(`#dt-cols col[data-col="${key}"]`);
    h.onclick = e => e.stopPropagation();
    h.ondblclick = e => { e.stopPropagation(); delete prefs.colWidths[key]; savePrefs(); renderGrid(); };
    h.onpointerdown = e => {
      e.preventDefault(); e.stopPropagation();
      const x0 = e.clientX, w0 = colW(c);
      h.setPointerCapture(e.pointerId); h.classList.add("active"); document.body.classList.add("dt-resizing");
      h.onpointermove = ev => {
        prefs.colWidths[key] = Math.max(MIN_COL_W, Math.round(w0 + ev.clientX - x0));
        colEl.style.width = prefs.colWidths[key] + "px"; applyTableWidth();
      };
      h.onpointerup = () => {
        h.onpointermove = h.onpointerup = null; h.classList.remove("active"); document.body.classList.remove("dt-resizing");
        justResized = true; setTimeout(() => { justResized = false; }, 0);
        savePrefs();
      };
    };
  });
  document.querySelectorAll("#dt-head th[data-sort]").forEach(th => th.onclick = () => {
    if (justResized) return;
    const k = th.dataset.sort;
    guard(() => { prefs.sort = {key: k, dir: prefs.sort.key === k ? -prefs.sort.dir : 1}; savePrefs(); reload(); });
  });
  $("dt-select-all").onchange = e => {
    const on = e.target.checked;
    guard(() => { state.rows.forEach(d => on ? state.selected.add(d.id) : state.selected.delete(d.id)); selectionChanged(); }, render);
  };
}

function cell(d, key) {
  const def = COLUMN_DEFS.find(c => c.key === key), v = eff(d, key);
  if (key === "process_code") return `<td>${pcBadge(v)}</td>`;
  if (key === "byte_size") return `<td class="dt-num">${fmtBytes(v)}</td>`;
  if (def.num) return `<td class="dt-num">${esc(v)}</td>`;
  if (def.cls === "dt-tags") return `<td class="dt-tags">${(v || []).map(t => `<span class="badge text-bg-light border dt-tag">${esc(t)}</span>`).join("")}</td>`;
  if (def.clip) return `<td class="small text-body-secondary" title="${esc(v)}">${esc(v)}</td>`;
  if (key === "last_updated") return `<td class="small" title="Created ${esc(fmtTime(d.created_at))}${d.updated_at ? ", updated " + esc(fmtTime(d.updated_at)) : ""} (UTC)">${esc(fmtTime(v))}</td>`;
  if (key === "filename") return `<td class="dt-mono small">${esc(v)}</td>`;
  if (key === "save_status") return `<td class="small" title="${esc(SAVE_STATUSES[v] || "")}">${esc(v)}</td>`;
  if (key === "index_process_type") return `<td class="small">${v ? esc(indexText(v)) : ""}</td>`;
  return `<td class="${def.cls || ""}">${esc(v)}</td>`;
}

function renderGrid() {
  renderHead();
  const rows = state.rows;
  $("dt-body").innerHTML = rows.length ? rows.map(d => {
    const cls = [state.pending.has(d.id) && "dt-dirty", state.selected.has(d.id) && "dt-sel", isFocused(d.id) && "dt-focus"].filter(Boolean).join(" ");
    const anom = eff(d, "anomaly") ? ` <i class="bi bi-exclamation-triangle-fill text-danger" title="Anomaly: ${esc(eff(d, "anomaly_comment"))}"></i>` : "";
    return `<tr data-id="${d.id}" class="${cls}">
      <td class="dt-frz dt-frz-1"><input type="checkbox" class="form-check-input dt-row-sel" aria-label="Select ${esc(docName(d))}" ${state.selected.has(d.id) ? "checked" : ""}></td>
      <td class="dt-frz dt-frz-2"><a class="dt-label" href="${esc(d.url)}" target="_blank" rel="noopener" title="Open document in a new tab">${docNameHtml(d)} <i class="bi bi-box-arrow-up-right small"></i></a>${anom}</td>
      ${prefs.columns.filter(k => COLUMN_DEFS.some(c => c.key === k)).map(k => cell(d, k)).join("")}
    </tr>`;
  }).join("") : "";
  // no rows: a centered message across the card, and no paging row (unless
  // a later page came up empty, where Previous is still needed)
  // while loading, or after a failed load, one message takes the place of
  // the table, the paging row and the editor
  const empty = !rows.length, loading = state.loading, failed = !loading && !!state.loadError;
  const hide = loading || failed;
  $("dt-empty").innerHTML = loading
    ? `<span class="spinner-border spinner-border-sm me-1"></span> Loading documents...`
      + (state.slow ? `<div class="small mt-2">The server is busy; this can take a minute.</div>` : "")
    : failed
    ? `<div class="text-danger mb-2"><i class="bi bi-exclamation-triangle me-1"></i>${esc(state.loadError)}</div>`
      + `<button type="button" class="btn btn-sm btn-outline-secondary" id="dt-retry"><i class="bi bi-arrow-clockwise me-1"></i> Try again</button>`
    : empty ? emptyText() : "";
  $("dt-empty").classList.toggle("d-none", !hide && !empty);
  $("dt-scroll").classList.toggle("d-none", hide);
  $("dt-editor").classList.toggle("d-none", hide);
  $("dt-toolbar").classList.toggle("d-none", hide);
  $("dt-footer").classList.toggle("d-none", hide || (empty && state.page === 0));
  const retry = $("dt-retry");
  if (retry) retry.onclick = () => (state.cursors[state.page] === undefined ? reload() : loadPage(state.page, {withTotal: true}));

  document.querySelectorAll("#dt-body tr[data-id]").forEach(tr => {
    const id = +tr.dataset.id;
    tr.onclick = e => {
      if (e.target.closest("a, select, input, button")) return;
      if (!state.selected.size && state.focus === id) return;
      guard(() => { state.selected.clear(); state.focus = id; selectionChanged(); });
    };
    tr.querySelector(".dt-row-sel").onchange = e => {
      const on = e.target.checked;
      guard(() => { on ? state.selected.add(id) : state.selected.delete(id); selectionChanged(); }, render);
    };
  });
  $("dt-select-all").checked = rows.length > 0 && rows.every(d => state.selected.has(d.id));
  renderSummary();
}
function emptyText() {
  const where = normPrefix() ? ` under <code>${esc(normPrefix())}</code>` : "";
  let code = prefs.pcFilter !== null && !anyCode() ? ` with process code <code>${esc(codeName(prefs.pcFilter))}</code>` : "";
  if (prefs.pcFilter === "save" && prefs.saveFilter !== null && prefs.saveFilter !== undefined)
    code += ` and save status <code>${esc(codeName(prefs.saveFilter))}</code>`;
  if (prefs.docTypeFilter) code += ` and doc type <code>${esc(prefs.docTypeFilter)}</code>`;
  return `No documents${where}${code}${prefs.anomalyOnly && state.seesAnomalies ? " and an anomaly flag" : ""}.`;
}
function renderSummary() {
  const total = state.total;
  const where = normPrefix() ? ` under <code>${esc(normPrefix())}</code>` : "";
  // the list shows the loading spinner; the summary just steps aside
  $("dt-summary").innerHTML = state.loading || state.loadError || total === null ? ""
    : `<strong>${total}</strong> document${total === 1 ? "" : "s"}${where}`;
  const start = state.rows.length ? state.page * prefs.pageSize + 1 : 0;
  $("dt-page-summary").textContent = state.rows.length
    ? `Showing ${start}-${start + state.rows.length - 1}${total !== null ? ` of ${total}` : ""}` : "";
  $("dt-page-prev").disabled = state.loading || state.page === 0;
  $("dt-page-next").disabled = state.loading || !state.nextCursor;
  $("dt-page-size").value = String(prefs.pageSize);
}
const isFocused = id => state.selected.size ? false : state.focus === id;

function render() { renderFilters(); renderGrid(); renderToolbar(); renderEditor(); }

function selectionChanged() {
  state.batch = state.selected.size > 1 ? newBatchDraft() : null;
  if (state.selected.size === 1) state.focus = [...state.selected][0];
  render();
}

// ---------- editor pieces ----------
function pillsHtml(field, values, current) {
  const all = [...new Set([...values, ...(current || [])])];
  return `<div class="dt-pills" data-field="${field}">${all.map(v => `<button type="button" class="btn btn-sm rounded-pill ${(current || []).includes(v) ? "btn-secondary" : "btn-outline-secondary"}" data-v="${esc(v)}">${esc(v)}</button>`).join("")}</div>`;
}
function fld(field, label, body, hint = "") {
  return `<div class="dt-fld d-flex flex-column gap-1" data-fld="${field}"><div class="small fw-semibold">${label}</div>${body}${hint ? `<div class="form-text mt-0">${hint}</div>` : ""}</div>`;
}
const fieldTitle = f => ({doc_type: "Doc type", doc_structure: "Structure", doc_scope: "Scope", language: "Language", filename: "File name", index_process_type: "Indexing", comments: "Comments"})[f] || f;
// indexing is curated only while a save is pending (the server enforces it too)
const indexingEditable = d => eff(d, "process_code") === "save" && d.save_status === "pending";
// an empty indexing type reads "(blank)" everywhere
const indexText = v => INDEX_PROCESS_TEXT[v] || (v ? v : "(blank)");
// the dropdowns' value for "(blank)" ("" is "(leave as is)" in the batch editor)
const INDEX_BLANK = "(blank)";
const indexValue = v => v === INDEX_BLANK ? null : v;
// a single-select dropdown; first = an extra first option, e.g. ["", "(leave as is)"]
function indexingSelect(id, cur, first) {
  const opts = [...(first ? [first] : []), ...Object.entries(INDEX_PROCESS_TEXT), [INDEX_BLANK, "(blank)"]];
  const sel = first ? (cur || "") : (cur || INDEX_BLANK);
  return `<select class="form-select form-select-sm w-auto" id="${id}" aria-label="Indexing">${opts.map(([v, t]) =>
    `<option value="${esc(v)}" ${sel === v ? "selected" : ""}>${esc(t)}</option>`).join("")}</select>`;
}

// ---------- toolbar (top of the grid) ----------
// Row 1: only the actions every target document allows (they depend on the
// process code, see documents.CODE_ACTIONS), plus the Flag/Clear anomaly toggle.
// Row 2: Apply changes, Revert changes, previous/next record.
const TOOLBAR_ACTIONS = [
  {act: "check",    label: "Check",    cls: "btn-outline-primary", from: ["", "new"]},
  {act: "review",   label: "Review",   cls: "btn-outline-primary"},
  {act: "escalate", label: "Escalate", cls: "btn-outline-primary"},
  {act: "check",    label: `<i class="bi bi-chevron-left"></i>Back to check`, cls: "btn-outline-secondary", from: ["reject", "defer", "postpone", "save"], title: "Send back to check"},
  {act: "reject",   label: "Reject",   cls: "btn-outline-warning dt-btn-reject"},
  {act: "defer",    label: "Defer",    cls: "btn-outline-secondary"},
  {act: "postpone", label: "Postpone", cls: "btn-outline-secondary"},
  {act: "save",     label: "Save",     cls: "btn-outline-success"},
  {act: "schedule", label: `<i class="bi bi-cloud-upload"></i> Schedule for save`, cls: "btn-outline-success", title: "Let the uploader save it to the server"},
  {act: "unschedule", label: "Unschedule", cls: "btn-outline-secondary", title: "Back to pending, before the uploader takes it"},
];
// The workflow stages, always on show so the chain stays visible from any
// document; a stage that does not apply is greyed with a note saying when it
// does (#177). Schedule/Unschedule stay contextual: they belong to the save
// queue rather than to the stage chain, and only doc_admin ever sees them.
const STAGE_ORDER = ["check", "review", "escalate", "reject", "defer", "postpone", "save"];
const QUEUE_ACTIONS = ["schedule", "unschedule"];
// why a greyed stage is out of reach. The server decides what applies (see
// documents.CODE_ACTIONS); these strings only explain it.
const WHEN_AVAILABLE = {
  check:    "Available for a new document, or to send one back from reject, defer, postpone or save",
  review:   "Available for a new document, or one at check",
  escalate: "Available for a new document, or one at review",
};

// documents the buttons act on: the ticked rows, else the focused one
function targets() {
  if (state.selected.size) return [...state.selected].map(docById).filter(Boolean);
  const d = state.focus && docById(state.focus);
  return d ? [d] : [];
}
const batchChanged = () => !!state.batch && (Object.values(state.batch.multi).some(m => Object.keys(m).length) || !!state.batch.index);
const dirty = () => state.pending.size > 0 || batchChanged();

function renderToolbar() {
  const docs = targets(), n = docs.length;
  const allow = (act, from) => n > 0 && docs.every(d => (d.actions || []).includes(act)
    && (!from || from.includes(eff(d, "process_code") || "")));
  // off = greyed: shown, explained, but not clickable (the handler checks too)
  const btn = (act, cls, label, title, off) =>
    `<button type="button" class="btn btn-sm ${cls}${off ? " dt-off" : ""}" data-act="${act}"
      ${off ? 'aria-disabled="true"' : ""} title="${esc(title)}">${label}</button>`;
  // one button per stage: the wording that fits where the document is now
  // ("Back to check" on a rejected one), else the plain forward wording
  const variant = act => {
    const all = TOOLBAR_ACTIONS.filter(a => a.act === act);
    return all.find(a => allow(a.act, a.from)) || all[0];
  };
  // why a stage is greyed. With nothing selected the row is replaced by a
  // message anyway, so there is no document to name.
  const why = act => n !== 1 ? (n ? "Not available for every document you have ticked" : "")
    : WHEN_AVAILABLE[act] || `Not available while this document is at ${codeName(eff(docs[0], "process_code"))}`;
  const stages = STAGE_ORDER.filter(act => state.stageActions.includes(act)).map(act => {
    const a = variant(act), on = allow(a.act, a.from);
    return btn(a.act, a.cls, a.label, on ? (a.title || (PROCESS_CODES[act] || {}).d || "") : why(act), !on);
  }).join("");
  // the save queue's own moves, still only when they apply
  const queue = TOOLBAR_ACTIONS.filter(a => QUEUE_ACTIONS.includes(a.act) && allow(a.act, a.from))
    .map(a => btn(a.act, a.cls, a.label, a.title, false)).join("");
  const allFlagged = n > 0 && docs.every(d => eff(d, "anomaly"));
  $("dt-tb-actions").innerHTML = !n ? `<span class="small text-body-secondary">No document selected</span>`
    : stages + queue
      + (allFlagged
        ? btn("clear_anomaly", "btn-outline-danger", `<i class="bi bi-exclamation-triangle"></i> Clear anomaly`, "Clear the anomaly flag and anomaly comment", false)
        : btn("anomaly", "btn-outline-danger", `<i class="bi bi-exclamation-triangle"></i> Flag anomaly`, "Flag as an anomaly and say why", false));
  const single = state.selected.size <= 1 && n === 1;
  const idx = single ? state.rows.findIndex(x => x.id === docs[0].id) : -1;
  const changes = dirty();
  $("dt-tb-apply").disabled = !changes;
  $("dt-tb-revert").disabled = !changes;
  $("dt-tb-prev").disabled = !(single && (idx > 0 || (idx === 0 && state.page > 0)));
  $("dt-tb-next").disabled = !(single && idx >= 0 && (idx < state.rows.length - 1 || state.nextCursor));
  $("dt-tb-actions").querySelectorAll("[data-act]").forEach(b => b.onclick = () => {
    if (b.classList.contains("dt-off")) return;
    openAction(targets(), b.dataset.act);
  });
}

// Apply changes: show what will be saved, then save on confirm
function applyChanges() {
  const docs = targets();
  if (state.selected.size > 1 && batchChanged()) {
    applyBatch(docs);                     // the draft becomes per-document edits
    state.batch = newBatchDraft();
    renderEditor();
  }
  const withEdits = [...state.pending.keys()].map(docById).filter(Boolean);
  if (!withEdits.length) return render();
  const show = (f, v) => f === "index_process_type" ? indexText(v)
    : Array.isArray(v) ? (v.length ? v.join(", ") : "(none)") : (v === "" || v === null || v === undefined ? "(empty)" : v);
  $("dt-apply-body").innerHTML = withEdits.map(d => {
    const p = state.pending.get(d.id), fields = CURATED.filter(f => f in p);
    return fields.map((f, i) => `<tr>
      ${i === 0 ? `<td class="dt-mono" rowspan="${fields.length}">${docNameHtml(d)}</td>` : ""}
      <td>${esc(fieldTitle(f))}</td>
      <td class="${f === "comments" ? "dt-diff" : ""}"><span class="text-body-secondary text-decoration-line-through">${esc(show(f, d[f]))}</span> &rarr; ${esc(show(f, p[f]))}</td></tr>`).join("");
  }).join("");
  $("dt-apply-title").textContent = `Apply changes to ${withEdits.length} document${withEdits.length === 1 ? "" : "s"}?`;
  $("dt-apply-error").classList.add("d-none");
  $("dt-apply-confirm").disabled = false;
  bootstrap.Modal.getOrCreateInstance($("dt-apply-modal")).show();
}
async function confirmApply() {
  const withEdits = [...state.pending.keys()].map(docById).filter(Boolean);
  $("dt-apply-confirm").disabled = true;
  try {
    await commit(withEdits, null);
    bootstrap.Modal.getInstance($("dt-apply-modal")).hide();
    toast(`Saved changes to ${withEdits.length} document(s)`);
    showError("");
  } catch (e) {
    $("dt-apply-error").textContent = e.status === 503 ? "The database is unavailable right now; the changes were not saved." : `Couldn't save the changes: ${e.message}`;
    $("dt-apply-error").classList.remove("d-none");
    $("dt-apply-confirm").disabled = false;
  }
  render();
}
function revertChanges() {
  state.pending.clear();
  if (state.batch) state.batch = newBatchDraft();
  render();
}

// Anything that is about to change what the info panel shows asks first
// when there are unsaved changes: Discard runs the change, Cancel stays.
let guardPending = null;
function guard(fn, onCancel) {
  if (!dirty()) return fn();
  guardPending = {fn, onCancel, done: false};
  const n = state.pending.size || state.selected.size;
  $("dt-confirm-text").textContent = `You have unsaved changes on ${n} document${n === 1 ? "" : "s"}. Discard them?`;
  bootstrap.Modal.getOrCreateInstance($("dt-confirm-modal")).show();
}

// ---------- page thumbnail + viewer (Commons files only) ----------
function pageThumb(d, page, width) {
  if (!d.commons_file || !d.commons_hash) return null;
  const n = encodeURIComponent(d.commons_file);
  return `https://upload.wikimedia.org/wikipedia/commons/thumb/${d.commons_hash}/${n}/page${page}-${width}px-${n}.jpg`;
}
const insp = {doc: null, page: 1, aspect: 0.7};
function inspWidth() {
  const st = document.querySelector(".dt-insp-stage");
  const need = Math.min(st.clientWidth - 32, (st.clientHeight - 16) * insp.aspect) * (window.devicePixelRatio || 1);
  return THUMB_WIDTHS.find(x => x >= need) || THUMB_WIDTHS[THUMB_WIDTHS.length - 1];
}
function inspShow() {
  const d = insp.doc, n = d.page_count || 1, p = insp.page;
  $("dt-insp-title").textContent = docName(d);
  $("dt-insp-count").textContent = n;
  $("dt-insp-page").max = n; $("dt-insp-page").value = p;
  $("dt-insp-prev").disabled = p <= 1; $("dt-insp-next").disabled = p >= n;
  $("dt-insp-open").href = d.url + (p > 1 ? `?page=${p}` : "");
  const img = $("dt-insp-img"), w = inspWidth();
  $("dt-insp-msg").hidden = false; $("dt-insp-msg").textContent = `Loading page ${p}...`;
  img.style.opacity = .35;
  img.onload = () => {
    if (img.naturalWidth) insp.aspect = img.naturalWidth / img.naturalHeight;
    img.style.opacity = 1; $("dt-insp-msg").hidden = true;
  };
  img.onerror = () => { img.style.opacity = 0; $("dt-insp-msg").textContent = "Couldn't load this page from Wikimedia."; };
  img.alt = `${docName(d)}, page ${p}`;
  img.src = pageThumb(d, p, w);
  if (p < n) new Image().src = pageThumb(d, p + 1, w);   // warm the next page
}
function openInspector(d, page = 1) { insp.doc = d; insp.page = page; $("dt-insp").hidden = false; inspShow(); $("dt-insp-close").focus(); }
function closeInspector() { $("dt-insp").hidden = true; $("dt-insp-img").removeAttribute("src"); insp.doc = null; }
function inspGo(p) { if (!insp.doc) return; insp.page = Math.min(Math.max(1, p), insp.doc.page_count || 1); inspShow(); }

// ---------- single-document editor ----------
async function loadDetail(id) {
  if (state.detail.has(id)) return;
  state.detail.set(id, null);   // loading
  try {
    state.detail.set(id, await api("GET", `/documents/${id}`));
  } catch (e) {
    state.detail.set(id, {error: e.message});
  }
  if (!state.selected.size && state.focus === id) renderEditor();
}
function detailHtml(d) {
  const det = state.detail.get(d.id);
  if (det === undefined || det === null) return `<div class="small text-body-secondary"><span class="spinner-border spinner-border-sm me-1"></span> Loading locations...</div>`;
  if (det.error) return `<div class="small text-danger">Couldn't load locations: ${esc(det.error)}</div>`;
  const locs = det.locations || [];
  const locHtml = locs.length
    ? locs.map(l => `<span class="badge rounded-pill text-bg-light border fw-normal me-1" title="${esc([l.name, l.region, l.country].filter(Boolean).join(", "))}">${esc(l.name)} <span class="text-body-secondary">${esc([l.region, l.country].filter(Boolean).join(", "))}</span></span>`).join("")
    : `<span class="fst-italic text-body-secondary small">${esc(LOCATION_STATUS_TEXT[d.location_status] || "None")}</span>`;
  const pages = (det.owning_pages || []).map(p =>
    `<a href="#" class="dt-open-page small me-2" data-title="${esc(p.title)}" title="Open ${esc(p.title)} in Browse"><i class="bi bi-file-earmark-text"></i> ${esc(p.label || p.title)}</a>`).join("");
  return `<div class="border-top pt-2"><span class="dt-ro-k">Locations</span>${locHtml}</div>
    ${pages ? `<div class="border-top pt-2"><span class="dt-ro-k">Browse</span>${pages}</div>` : ""}`;
}

function renderEditor() {
  const ed = $("dt-editor-body");   // the toolbar above it is drawn separately
  const n = state.selected.size;
  if (n > 1) return renderBatchEditor(ed);
  const id = n === 1 ? [...state.selected][0] : state.focus;
  const d = id && docById(id);
  if (!d) {
    ed.innerHTML = `<div class="card-body text-center text-body-secondary small py-5">Click a row to edit that document.<br>Tick rows to edit several at once.</div>`;
    return;
  }
  loadDetail(d.id);
  const idx = state.rows.findIndex(x => x.id === d.id);
  const pos = idx >= 0 ? state.page * prefs.pageSize + idx + 1 : null;
  const thumb = pageThumb(d, 1, 120);
  ed.innerHTML = `
    <div class="card-header bg-body d-flex flex-column gap-1">
      <div class="d-flex align-items-center gap-2">
        ${thumb ? `<button type="button" class="dt-thumb" id="dt-ed-thumb" title="View pages" aria-label="View pages of ${esc(docName(d))}"><img src="${thumb}" alt=""></button>` : ""}
        <a class="dt-label fw-semibold" href="${esc(d.url)}" target="_blank" rel="noopener">${docNameHtml(d)} <i class="bi bi-box-arrow-up-right small"></i></a>
        <span class="ms-auto">${pcBadge(eff(d, "process_code"))}</span>
      </div>
      <div class="small text-body-secondary">${pos ? `${pos}${state.total !== null ? ` of ${state.total}` : ""} in this list` : "Not in the current list"}</div>
    </div>
    <div class="card-body">
      <div class="bg-body-tertiary rounded p-2 small d-flex flex-column gap-1">
        <div>${esc(d.page_description)}</div>
        <div class="text-body-secondary">${esc(d.page_native_description)}</div>
        <div class="d-flex gap-3 flex-wrap text-body-secondary">${d.years ? `<span>${esc(d.years)}</span>` : ""}${d.page_count ? `<span>${d.page_count} pages</span>` : ""}<span>${fmtBytes(d.byte_size)}</span></div>
        ${detailHtml(d)}
      </div>
      <div class="dt-curated"><div class="dt-curated-title">Curated information</div>
        ${fld("doc_type", "Doc type", pillsHtml("doc_type", DOC_TYPES, eff(d, "doc_type")))}
        ${fld("doc_structure", "Structure", pillsHtml("doc_structure", DOC_STRUCTURES, eff(d, "doc_structure")))}
        ${fld("doc_scope", "Scope", pillsHtml("doc_scope", DOC_SCOPES, eff(d, "doc_scope")))}
        ${fld("language", "Language", pillsHtml("language", LANGUAGES, eff(d, "language")))}
        ${fld("filename", "File name", `<input class="form-control form-control-sm dt-mono" id="dt-ed-filename" value="${esc(eff(d, "filename"))}">`)}
        ${indexingEditable(d) ? fld("index_process_type", "Indexing", indexingSelect("dt-ed-index", eff(d, "index_process_type")), "Can be changed until the save is scheduled.") : ""}
        ${fld("comments", "Comments", `<textarea class="form-control form-control-sm dt-comments" id="dt-ed-comments" rows="4" placeholder="No comments yet">${esc(eff(d, "comments") || "")}</textarea>`, "The team's notes on this document. Actions add a stamped line here; you can edit or clear what is already there.")}
      </div>
      ${eff(d, "anomaly") ? `<div class="alert alert-warning py-2 mb-0 small"><i class="bi bi-exclamation-triangle-fill"></i> <strong>Anomaly:</strong> ${esc(eff(d, "anomaly_comment")) || "(no comment)"}</div>` : ""}
    </div>`;
  markChanged(d);

  const after = () => { markChanged(d); renderGrid(); renderToolbar(); };
  const th = $("dt-ed-thumb");
  if (th) {
    th.onclick = () => openInspector(d);
    th.querySelector("img").onerror = () => th.remove();
  }
  ed.querySelectorAll(".dt-pills[data-field] .btn").forEach(b => b.onclick = () => {
    const f = b.parentElement.dataset.field, v = b.dataset.v, cur = eff(d, f) || [];
    setField(d, f, cur.includes(v) ? cur.filter(x => x !== v) : [...cur, v]);
    b.classList.toggle("btn-secondary"); b.classList.toggle("btn-outline-secondary");
    after();
  });
  $("dt-ed-filename").oninput = e => { setField(d, "filename", e.target.value); after(); };
  $("dt-ed-comments").oninput = e => { setField(d, "comments", e.target.value); after(); };
  const ix = $("dt-ed-index");
  if (ix) ix.onchange = () => { setField(d, "index_process_type", indexValue(ix.value)); after(); };
  ed.querySelectorAll(".dt-open-page").forEach(a => a.onclick = e => {
    e.preventDefault();
    if (typeof load_page_by_title === "function") { load_page_by_title(a.dataset.title); show_tab("nav-browse-tab"); }
  });
}
async function step(d, dlt) {
  const cur = state.rows.findIndex(x => x.id === d.id);
  const ni = cur + dlt;
  state.selected.clear();
  if (ni >= 0 && ni < state.rows.length) {
    state.focus = state.rows[ni].id;
    render();
    const tr = document.querySelector(`#dt-body tr[data-id="${state.focus}"]`); if (tr) tr.scrollIntoView({block: "nearest"});
  } else if (ni >= state.rows.length && state.nextCursor) {
    await loadPage(state.page + 1, {focus: "first"});
  } else if (ni < 0 && state.page > 0) {
    await loadPage(state.page - 1, {focus: "last"});
  }
}
function markChanged(d) {
  const p = state.pending.get(d.id) || {};
  document.querySelectorAll("#dt-editor .dt-fld").forEach(el => el.classList.toggle("dt-changed", el.dataset.fld in p));
}

// ---------- batch editor ----------
const newBatchDraft = () => ({multi: {doc_type: {}, doc_structure: {}, doc_scope: {}, language: {}}, index: ""});
function applyBatch(docs) {
  // apply the drafted add/remove per value to each document's pending edits
  const b = state.batch;
  docs.forEach(d => Object.entries(b.multi).forEach(([f, m]) => {
    if (!Object.keys(m).length) return;
    let cur = [...(eff(d, f) || [])];
    Object.entries(m).forEach(([v, act]) => { cur = act === "add" ? (cur.includes(v) ? cur : [...cur, v]) : cur.filter(x => x !== v); });
    setField(d, f, cur);
  }));
  if (b.index) docs.forEach(d => { if (indexingEditable(d)) setField(d, "index_process_type", indexValue(b.index)); });
}
function renderBatchEditor(ed) {
  const docs = [...state.selected].map(docById).filter(Boolean), n = docs.length, b = state.batch || (state.batch = newBatchDraft());
  const dist = {};
  docs.forEach(d => { const c = codeName(eff(d, "process_code")); dist[c] = (dist[c] || 0) + 1; });
  const multiField = (f, values) => {
    const all = [...new Set([...values, ...docs.flatMap(d => eff(d, f) || [])])];
    return `<div class="dt-pills" data-bfield="${f}">${all.map(v => {
      const have = docs.filter(d => (eff(d, f) || []).includes(v)).length, act = b.multi[f][v];
      const cls = act === "add" ? "btn-secondary" : act === "remove" ? "btn-outline-danger dt-rm" : have === n ? "btn-secondary" : have ? "btn-outline-secondary dt-mixed" : "btn-outline-secondary";
      return `<button type="button" class="btn btn-sm rounded-pill ${cls}" data-v="${esc(v)}" title="${have} of ${n} have it. Click to add to all, again to remove from all, again to leave as is.">${act === "add" ? "+ " : ""}${esc(v)}${have && have < n && !act ? ` <span class="small opacity-75">${have}/${n}</span>` : ""}</button>`;
    }).join("")}</div>`;
  };
  const codes = Object.keys(dist);
  // indexing only when every selected document is a pending save
  const allPending = docs.every(indexingEditable);
  const idist = {};
  docs.forEach(d => { const k = indexText(eff(d, "index_process_type")); idist[k] = (idist[k] || 0) + 1; });
  const indexNow = Object.entries(idist).map(([k, v]) => `${k} ${v}`).join(", ");
  ed.innerHTML = `
    <div class="card-header bg-body">
      <div class="fw-semibold">${n} documents selected</div>
      <div class="small text-body-secondary">Fields you don't touch stay as they are on each document.</div>
      ${codes.length > 1 ? `<div class="small text-body-secondary">Process codes: ${Object.entries(dist).map(([k, v]) => `${esc(k)} ${v}`).join(", ")}. Only the steps they all share are active.</div>` : ""}
    </div>
    <div class="card-body">
      <div class="dt-curated"><div class="dt-curated-title">Curated information</div>
        ${fld("doc_type", "Doc type", multiField("doc_type", DOC_TYPES), "Striped = some have it. Click to add to all, again to remove from all.")}
        ${fld("doc_structure", "Structure", multiField("doc_structure", DOC_STRUCTURES))}
        ${fld("doc_scope", "Scope", multiField("doc_scope", DOC_SCOPES))}
        ${fld("language", "Language", multiField("language", LANGUAGES))}
        ${allPending ? fld("index_process_type", "Indexing", indexingSelect("dt-bed-index", b.index, ["", "(leave as is)"]), `Now: ${esc(indexNow)}. Can be changed until the saves are scheduled.`) : ""}
      </div>
    </div>`;
  Object.keys(b.multi).forEach(f => ed.querySelector(`[data-fld="${f}"]`).classList.toggle("dt-changed", Object.keys(b.multi[f]).length > 0));
  const bix = $("dt-bed-index");
  if (bix) {
    bix.closest(".dt-fld").classList.toggle("dt-changed", !!b.index);
    bix.onchange = () => { b.index = bix.value; renderEditor(); renderToolbar(); };
  }
  ed.querySelectorAll("[data-bfield] .btn").forEach(x => x.onclick = () => {
    const m = b.multi[x.parentElement.dataset.bfield], v = x.dataset.v;
    m[v] = m[v] === undefined ? "add" : m[v] === "add" ? "remove" : undefined;
    if (m[v] === undefined) delete m[v];
    renderEditor(); renderToolbar();
  });
}

// ---------- saving ----------
// POST one request per group of documents whose pending curated edits are
// identical; the action (if any) rides along when every document shares one
// group, otherwise it follows as its own request.
async function commit(docs, actionBody) {
  const groups = new Map();
  docs.forEach(d => {
    const p = state.pending.get(d.id) || {};
    const curated = Object.fromEntries(CURATED.filter(f => f in p).map(f => [f, p[f]]));
    const key = JSON.stringify(curated);
    if (!groups.has(key)) groups.set(key, {curated, ids: []});
    groups.get(key).ids.push(d.id);
  });
  const changed = [];
  const post = async body => { const r = await api("POST", "/documents", body); changed.push(...(r.documents || [])); };
  const list = [...groups.values()];
  if (actionBody && list.length === 1) {
    const g = list[0];
    await post({ids: g.ids, ...actionBody, ...(Object.keys(g.curated).length ? {curated: g.curated} : {})});
  } else {
    for (const g of list) if (Object.keys(g.curated).length) await post({ids: g.ids, curated: g.curated});
    if (actionBody) await post({ids: docs.map(d => d.id), ...actionBody});
  }
  applyChanged(changed, docs.map(d => d.id));
  return changed;
}
// patch the changed rows in place; rows that left this list's filter drop out
function applyChanged(changed, ids) {
  ids.forEach(id => state.pending.delete(id));
  let removed = 0;
  changed.forEach(d => {
    state.known.set(d.id, d);
    state.detail.delete(d.id);
    const i = state.rows.findIndex(x => x.id === d.id);
    if (i < 0) return;
    if (matchesFilter(d)) state.rows[i] = d;
    else { state.rows.splice(i, 1); removed++; state.selected.delete(d.id); }
  });
  if (removed && state.total !== null) state.total = Math.max(0, state.total - removed);
  return removed;
}

// ---------- action dialog ----------
let action = null;
function stamp(from, to) {
  const user = currentUser();
  const day = new Date().toISOString().slice(0, 10);
  const who = (user.name || "").trim();
  let head = `[${day}${who ? " " + who : ""}]`;
  if (to) head += ` ${from === undefined ? "" : codeName(from) + " -> "}${to}`;
  return head + ": ";
}
function openAction(docs, act) {
  const isAnom = act === "anomaly", isClear = act === "clear_anomaly";
  const isSched = act === "schedule" || act === "unschedule";
  if (isClear) docs = docs.filter(d => eff(d, "anomaly"));
  if (isAnom) docs = docs.filter(d => !eff(d, "anomaly"));
  const n = docs.length, one = n === 1 ? docs[0] : null;
  const from = [...new Set(docs.map(d => eff(d, "process_code") || ""))];
  const who = one ? `<span class="dt-mono">${esc(docName(one))}</span>` : `${n} documents`;
  const sum = f => docs.reduce((a, d) => a + (+d[f] || 0), 0);
  const size = sum("byte_size"), pages = sum("page_count");
  const totals = size || pages ? ` (${[size ? fmtBytes(size) : "", pages ? `${pages.toLocaleString()} pages` : ""].filter(Boolean).join(", ")})` : "";
  $("dt-action-title").innerHTML = isClear ? "Clear anomaly" : isAnom ? `<i class="bi bi-exclamation-triangle"></i> Flag anomaly`
    : act === "schedule" ? `<i class="bi bi-cloud-upload"></i> Schedule save` : act === "unschedule" ? "Unschedule save"
    : `Set process code to ${pcBadge(act)}`;
  const statuses = [...new Set(docs.map(d => d.save_status || "(blank)"))].map(s => `<code>${esc(s)}</code>`).join(", ");
  $("dt-action-summary").innerHTML = act === "schedule" ? `Schedule ${who}${totals} for the uploader to save to the server. Save status ${statuses} -> <code>scheduled</code>.`
    : act === "unschedule" ? `Take ${who} back to <code>pending</code>. The uploader will not save ${one ? "it" : "them"} until scheduled again.`
    : isClear
    ? `Clear the anomaly flag and anomaly comment on ${who}.` + (one ? `<div class="small text-body-secondary mt-1">Current comment: ${esc(eff(one, "anomaly_comment")) || "(none)"}</div>` : "")
    : isAnom ? `Flag ${who} as an anomaly. The process code stays ${from.map(pcBadge).join(", ")}.`
    : `Move ${who} from ${from.map(pcBadge).join(", ")} to ${pcBadge(act)}.`
      + (from.includes("save") ? ` Nothing has been saved yet, so the save status and indexing choice are cleared.` : "");
  // pending curated edits are saved with the action
  if (state.batch && docs.length > 1) applyBatch(docs);
  // comments can run long: this list only says what changes, the Apply
  // changes dialog is where the whole old and new text is compared
  const clip = t => { t = String(t ?? "").replace(/\s+/g, " ").trim(); return t.length > 70 ? t.slice(0, 70) + "..." : (t || "(empty)"); };
  const curated = docs.flatMap(d => {
    const p = state.pending.get(d.id) || {};
    return CURATED.filter(f => f in p).map(f => `${one ? "" : esc(docName(d)) + " "}${fieldTitle(f)}: ${esc(f === "index_process_type" ? indexText(p[f]) : f === "comments" ? clip(p[f]) : Array.isArray(p[f]) ? (p[f].join(", ") || "(none)") : p[f])}`);
  });
  $("dt-action-changes").innerHTML = curated.length ? `<li class="list-unstyled">Curated changes saved with it:</li>` + curated.map(c => `<li>${c}</li>`).join("") : "";
  $("dt-action-changes").hidden = !curated.length;
  $("dt-action-text-label").textContent = isAnom ? "Anomaly comment" : "Comment";
  const t = $("dt-action-text");
  $("dt-action-index").value = "externally_indexed";   // default every time the dialog opens
  // saving names the indexing choice in the stamp: "check -> save(not indexed)",
  // or "save(blank)" when the indexing is left blank
  const saveStamp = () => stamp(from.length === 1 ? from[0] : undefined,
    `save(${(INDEX_PROCESS_TEXT[$("dt-action-index").value] || "blank").toLowerCase()})`);
  if (isAnom) {
    t.value = one ? (eff(one, "anomaly_comment") || "") : "";
    $("dt-action-text-hint").textContent = one ? "What is wrong with this document?" : `Sets the anomaly comment on all ${n}.`;
  } else {
    // the stamp is a suggestion: the user can edit or clear it
    const ss = [...new Set(docs.map(d => d.save_status || ""))];
    t.value = isClear ? stamp()
      : isSched ? stamp(ss.length === 1 ? ss[0] : undefined, act === "schedule" ? "scheduled" : "pending")
      : act === "save" ? saveStamp()
      : stamp(from.length === 1 ? from[0] : undefined, act);
    $("dt-action-text-hint").textContent = `Added on a new line after ${one ? "the document's" : "each document's"} current comments. Clear it to add no comment.`;
  }
  $("dt-action-text-row").hidden = isClear;   // clearing takes no text
  $("dt-action-index-row").hidden = act !== "save";
  // a single collided document can be renamed in the same step
  const rename = act === "schedule" && one && one.save_status === "collision";
  $("dt-action-filename-row").hidden = !rename;
  $("dt-action-filename").value = rename ? (eff(one, "filename") || "") : "";
  // a new indexing choice updates the stamp, keeping whatever was typed after it
  let lastStamp = act === "save" ? t.value : null;
  $("dt-action-index").onchange = () => {
    if (lastStamp === null) return;
    const next = saveStamp();
    if (t.value.startsWith(lastStamp)) t.value = next + t.value.slice(lastStamp.length);
    lastStamp = next;
  };
  $("dt-action-error").classList.add("d-none");
  $("dt-action-confirm").className = "btn " + (act === "reject" ? "btn-warning" : isAnom ? "btn-danger" : act === "schedule" ? "btn-success" : "btn-primary");
  $("dt-action-confirm").textContent = isClear ? "Clear anomaly" : isAnom ? "Flag anomaly" : act === "schedule" ? "Schedule for save" : act === "unschedule" ? "Unschedule" : `Confirm ${act}`;
  $("dt-action-confirm").disabled = false;
  action = {docs, act};
  const modal = bootstrap.Modal.getOrCreateInstance($("dt-action-modal"));
  modal.show();
  $("dt-action-modal").addEventListener("shown.bs.modal", () => t.focus(), {once: true});
}
async function confirmAction() {
  const {docs, act} = action;
  const text = $("dt-action-text").value;
  const isAnom = act === "anomaly";
  if (isAnom && !text.trim()) { $("dt-action-text").focus(); $("dt-action-text-hint").textContent = "Please say what the anomaly is."; return; }
  // a comment that is only the untouched stamp still records who did what
  const comment = !isAnom && act !== "clear_anomaly" && text.trim() ? text.trim() : undefined;
  const body = isAnom ? {action: act, anomaly_comment: text.trim()}
    // "" = the "(blank)" choice: the server saves with no indexing type
    : {action: act, ...(comment ? {comment} : {}), ...(act === "save" ? {index_process_type: $("dt-action-index").value} : {})};
  if (!$("dt-action-filename-row").hidden) {
    const name = $("dt-action-filename").value.trim();
    if (!name) { $("dt-action-filename").focus(); return; }
    setField(docs[0], "filename", name);     // saved together with the action
  }
  $("dt-action-confirm").disabled = true;
  // commit() drops rows that leave the list from the selection, so tell
  // afterSave() up front whether this was a batch
  const wasBatch = state.selected.size > 1;
  try {
    await commit(docs, body);
    bootstrap.Modal.getInstance($("dt-action-modal")).hide();
    const n = docs.length;
    toast(act === "clear_anomaly" ? `Cleared the anomaly on ${n} document(s)` : isAnom ? `Flagged ${n} document(s) as anomalies`
      : act === "schedule" ? `Scheduled ${n} document(s) for saving` : act === "unschedule" ? `Unscheduled ${n} document(s)`
      : `Moved ${n} document(s) to ${act}`);
    afterSave(docs, wasBatch);
  } catch (e) {
    $("dt-action-error").textContent = e.status === 503 ? "The database is unavailable right now; nothing was saved." : e.message;
    $("dt-action-error").classList.remove("d-none");
    $("dt-action-confirm").disabled = false;
  }
}
// keep working where the user was: the same document if it is still listed,
// else the one that moved into its place
function afterSave(docs, wasBatch) {
  const d0 = docs[0];
  if (wasBatch) { state.selected.clear(); state.batch = null; }
  if (!wasBatch && d0 && !state.rows.some(x => x.id === d0.id)) {
    const idx = Math.min(state.rows.length - 1, Math.max(0, lastIndexOf(d0.id)));
    state.focus = state.rows[idx] ? state.rows[idx].id : null;
  }
  render();
  // rows left the list: the page is now short and later offsets have moved,
  // so refill this page and recount quietly
  if (state.rows.length < prefs.pageSize && (state.nextCursor || state.page > 0)) {
    loadPage(state.page, {withTotal: true});
  }
}
let lastIdx = {};
const lastIndexOf = id => lastIdx[id] ?? 0;

// ---------- columns dialog ----------
let draftCols = [];
function renderColumnsList() {
  const order = [...draftCols, ...COLUMN_DEFS.map(c => c.key).filter(k => !draftCols.includes(k))];
  $("dt-columns-list").innerHTML = order.map(k => {
    const c = COLUMN_DEFS.find(x => x.key === k), on = draftCols.includes(k);
    return `<li class="list-group-item d-flex align-items-center gap-2 py-1 ${on ? "" : "text-body-secondary"}">
      <input class="form-check-input mt-0" type="checkbox" id="dt-col-${k}" data-col="${k}" ${on ? "checked" : ""}>
      <label class="form-check-label" for="dt-col-${k}">${esc(c.title)}</label>
      <span class="ms-auto" ${on ? "" : "hidden"}>
        <button class="btn btn-sm btn-link py-0" data-up="${k}" aria-label="Move ${esc(c.title)} up"><i class="bi bi-arrow-up"></i></button>
        <button class="btn btn-sm btn-link py-0" data-down="${k}" aria-label="Move ${esc(c.title)} down"><i class="bi bi-arrow-down"></i></button>
      </span></li>`;
  }).join("");
  document.querySelectorAll("#dt-columns-list [data-col]").forEach(cb => cb.onchange = () => {
    const k = cb.dataset.col;
    draftCols = cb.checked ? [...draftCols, k] : draftCols.filter(x => x !== k);
    renderColumnsList();
  });
  const move = (k, dlt) => {
    const i = draftCols.indexOf(k), j = i + dlt;
    if (j < 0 || j >= draftCols.length) return;
    [draftCols[i], draftCols[j]] = [draftCols[j], draftCols[i]];
    renderColumnsList();
  };
  document.querySelectorAll("#dt-columns-list [data-up]").forEach(b => b.onclick = () => move(b.dataset.up, -1));
  document.querySelectorAll("#dt-columns-list [data-down]").forEach(b => b.onclick = () => move(b.dataset.down, 1));
}

// ---------- wiring ----------
function wire() {
  const restorePrefix = () => { $("dt-prefix").value = prefs.prefix || ""; };
  $("dt-anomaly-only").onchange = e => {
    const on = e.target.checked;
    guard(() => { prefs.anomalyOnly = on; savePrefs(); reload(); }, renderFilters);
  };
  let prefixTimer;
  $("dt-prefix").oninput = e => {
    clearTimeout(prefixTimer);
    prefixTimer = setTimeout(() => {
      const v = e.target.value;
      guard(() => { prefs.prefix = v; savePrefs(); reload(); }, restorePrefix);
    }, 400);
  };
  $("dt-prefix-clear").onclick = () => guard(() => { $("dt-prefix").value = ""; prefs.prefix = ""; savePrefs(); reload(); }, restorePrefix);
  $("dt-refresh").onclick = () => guard(() => { state.detail.clear(); loadPage(state.page, {withTotal: true}); });
  $("dt-page-size").onchange = e => {
    const v = +e.target.value;
    guard(() => { prefs.pageSize = v; savePrefs(); reload(); }, renderSummary);
  };
  $("dt-page-prev").onclick = () => guard(() => { if (state.page > 0) loadPage(state.page - 1, {focus: "first"}); });
  $("dt-page-next").onclick = () => guard(() => { if (state.nextCursor) loadPage(state.page + 1, {focus: "first"}); });

  // toolbar row 2
  $("dt-tb-apply").onclick = applyChanges;
  $("dt-apply-confirm").onclick = confirmApply;
  $("dt-tb-revert").onclick = revertChanges;
  const stepFocused = dlt => { const d = targets()[0]; if (d) guard(() => step(d, dlt)); };
  $("dt-tb-prev").onclick = () => stepFocused(-1);
  $("dt-tb-next").onclick = () => stepFocused(1);

  // unsaved-changes dialog
  $("dt-confirm-discard").onclick = () => {
    const g = guardPending;
    if (!g) return;
    g.done = true;
    state.pending.clear();
    if (state.batch) state.batch = newBatchDraft();
    bootstrap.Modal.getInstance($("dt-confirm-modal")).hide();
    g.fn();
  };
  $("dt-confirm-modal").addEventListener("hidden.bs.modal", () => {
    const g = guardPending;
    guardPending = null;
    if (g && !g.done && g.onCancel) g.onCancel();
  });
  window.addEventListener("beforeunload", e => {
    if (state.started && dirty()) { e.preventDefault(); e.returnValue = ""; }
  });

  $("dt-open-columns").onclick = () => { draftCols = [...prefs.columns]; renderColumnsList(); bootstrap.Modal.getOrCreateInstance($("dt-columns-modal")).show(); };
  $("dt-columns-reset").onclick = () => { draftCols = [...DEFAULT_COLUMNS]; renderColumnsList(); };
  $("dt-columns-apply").onclick = () => {
    prefs.columns = [...draftCols]; savePrefs();
    bootstrap.Modal.getInstance($("dt-columns-modal")).hide();
    renderGrid();
  };

  $("dt-action-confirm").onclick = confirmAction;

  $("dt-insp-close").onclick = closeInspector;
  $("dt-insp-prev").onclick = () => inspGo(insp.page - 1);
  $("dt-insp-next").onclick = () => inspGo(insp.page + 1);
  $("dt-insp-page").onchange = e => inspGo(parseInt(e.target.value, 10) || 1);
  document.addEventListener("keydown", e => {
    if ($("dt-insp").hidden) return;
    if (e.key === "Escape") { closeInspector(); e.stopImmediatePropagation(); }
    else if (e.target.id !== "dt-insp-page" && (e.key === "ArrowRight" || e.key === "PageDown")) { inspGo(insp.page + 1); e.preventDefault(); }
    else if (e.target.id !== "dt-insp-page" && (e.key === "ArrowLeft" || e.key === "PageUp")) { inspGo(insp.page - 1); e.preventDefault(); }
  }, true);

  // remember where each row sat, so afterSave can pick its neighbour
  $("dt-body").addEventListener("click", () => { lastIdx = Object.fromEntries(state.rows.map((d, i) => [d.id, i])); }, true);
  $("dt-toolbar").addEventListener("click", () => { lastIdx = Object.fromEntries(state.rows.map((d, i) => [d.id, i])); }, true);
}

function fillPrefixSuggestions() {
  // archive labels, when the Archives tab has loaded them
  try {
    if (typeof archives !== "undefined" && Array.isArray(archives)) {
      $("dt-prefix-list").innerHTML = archives.map(a => `<option value="${esc(a.label)}"></option>`).join("");
    }
  } catch (e) { /* not loaded yet */ }
}

// one-time setup; every caller waits for the saved preferences, so a link's
// options are applied after them and never overwritten
let ready = null;
function init() {
  if (!ready) { state.started = true; wire(); ready = loadPrefs(); }
  return ready;
}
let linking = false;   // open_documents() is switching tabs itself

async function start(opts = {}) {
  fillPrefixSuggestions();
  await init();
  if (opts.prefix !== undefined) prefs.prefix = opts.prefix;
  if (opts.anomalies_only !== undefined) prefs.anomalyOnly = !!opts.anomalies_only;
  if (opts.process_code === "auto") {
    prefs.docTypeFilter = null;   // a link shows the page's documents of any type
    // show the linked page's documents: take the process code of the first
    // one under the prefix (any code this user can see)
    try {
      const q = new URLSearchParams({limit: "1", total: "0", sort: "label"});
      if (normPrefix()) q.set("prefix", normPrefix());
      const data = await api("GET", "/documents?" + q.toString());
      const first = (data.documents || [])[0];
      if (first) prefs.pcFilter = first.process_code || "";
    } catch (e) { /* keep the current filter */ }
  } else if (opts.process_code !== undefined) {
    prefs.pcFilter = opts.process_code;
  }
  $("dt-prefix").value = prefs.prefix || "";
  await reload();
}

// Entry point for other tabs, e.g. open_documents({prefix: "DAHMO/5/1"}).
// Options: prefix, process_code ("" = blank, "auto" = the code of the first
// document under the prefix), anomalies_only.
window.open_documents = function (opts = {}) {
  const tab = $("nav-documents-tab");
  if (!tab) return false;
  const first = !state.started;
  linking = true;          // the tab's shown event fires inside show()
  try { bootstrap.Tab.getOrCreateInstance(tab).show(); } finally { linking = false; }
  if (first) start(opts); else guard(() => start(opts));
  return true;
};

document.addEventListener("DOMContentLoaded", () => {
  const tab = $("nav-documents-tab");
  if (!tab) return;
  tab.addEventListener("shown.bs.tab", () => { if (!state.started && !linking) start(); });
  // Documents is the landing tab for users without Alerts/Watchlists
  if ($("nav-documents").classList.contains("active")) start();
});
})();
