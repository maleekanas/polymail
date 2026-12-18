// polymail web interface. No framework, no build step.
// Everything that comes from contact files is inserted with textContent, never innerHTML.
"use strict";

const $ = (sel) => document.querySelector(sel);
const LOG_FIELDS = ["timestamp", "campaign", "email", "language", "language_reason", "status",
  "attempts", "message_id", "error", "source"];

const state = {
  config: null,
  template: { yaml: "", html: "", text: "" },
  activeFile: "yaml",
  languages: [],
  contacts: [],
  log: [],            // rows of the current campaign
  sending: false,
  pauseRequested: false,
};

// ------------------------------------------------------------------ helpers
async function api(path, { method = "GET", json, form } = {}) {
  const headers = { "X-Polymail": "1" };
  let body;
  if (json !== undefined) { headers["Content-Type"] = "application/json"; body = JSON.stringify(json); }
  if (form) body = form;
  let resp;
  try {
    resp = await fetch(path, { method, headers, body, credentials: "same-origin" });
  } catch (err) {
    throw Object.assign(new Error("Network error: the server could not be reached."), { network: true });
  }
  let data = null;
  try { data = await resp.json(); } catch { /* not JSON: timeout page, proxy error */ }
  if (resp.status === 401 && path !== "/api/login") { showLogin(); }
  if (!resp.ok || data === null) {
    const message = (data && data.error) || `The server answered ${resp.status} ${resp.statusText || ""}`.trim();
    throw Object.assign(new Error(message), { status: resp.status, unknownOutcome: data === null });
  }
  return data;
}

function el(tag, text, cls) {
  const node = document.createElement(tag);
  if (text !== undefined && text !== null) node.textContent = String(text);
  if (cls) node.className = cls;
  return node;
}

function setText(sel, text) { $(sel).textContent = text || ""; }

function store(key, value) {
  try { localStorage.setItem(key, JSON.stringify(value)); return true; } catch { return false; }
}
function load(key, fallback) {
  try { const v = localStorage.getItem(key); return v === null ? fallback : JSON.parse(v); } catch { return fallback; }
}

function busy(button, on, label) {
  if (on) { button.dataset.label = button.textContent; button.textContent = label || "Working…"; button.disabled = true; }
  else { button.textContent = button.dataset.label || button.textContent; button.disabled = false; }
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const lower = (s) => String(s || "").trim().toLowerCase();

// ------------------------------------------------------------------ sign in
function showLogin(message) {
  $("#app-view").hidden = true; $("#who").hidden = true; $("#login-view").hidden = false;
  setText("#login-error", message || "");
  $("#password").focus();
}

async function boot() {
  try {
    const s = await api("/api/session");
    if (!s.configured) {
      showLogin();
      setText("#login-hint", "This site is not set up yet: add APP_PASSWORD in the Vercel project's environment variables, then redeploy.");
      return;
    }
    if (!s.authenticated) { showLogin(); return; }
    await startApp();
  } catch (err) {
    showLogin(err.message);
  }
}

$("#login-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const button = e.submitter || $("#login-form button");
  busy(button, true, "Signing in…");
  try {
    await api("/api/login", { method: "POST", json: { password: $("#password").value } });
    $("#password").value = "";
    await startApp();
  } catch (err) {
    setText("#login-error", err.message);
  } finally { busy(button, false); }
});

$("#logout").addEventListener("click", async () => {
  try { await api("/api/logout", { method: "POST" }); } finally { showLogin(); }
});

async function startApp() {
  $("#login-view").hidden = true; $("#app-view").hidden = false; $("#who").hidden = false;
  state.config = await api("/api/config");
  const c = state.config;
  setText("#sender-line", c.sender ? `From ${c.sender.from_name ? c.sender.from_name + " · " : ""}${c.sender.from_email}`
    + (c.smtp && c.smtp.host ? ` via ${c.smtp.host}` : " · no SMTP server") : "Sender not configured");
  setText("#max-upload", c.max_upload_mb);
  setText("#rate-line", `Sends ${c.rate_per_minute} emails a minute, ${c.batch_size} per request.`);
  $("#load-unsubscribed").hidden = !(c.unsubscribe && c.unsubscribe.mode === "kv");
  const box = $("#problems");
  box.replaceChildren();
  if (c.problems && c.problems.length) {
    box.append(el("strong", "Setup notes"));
    const ul = el("ul");
    c.problems.forEach((p) => ul.append(el("li", p)));
    box.append(ul);
    box.hidden = false;
  } else { box.hidden = true; }

  const saved = load("polymail:template", null);
  if (saved && (saved.yaml || saved.html)) { state.template = saved; }
  else { state.template = await api("/api/template/default"); }
  showFile("yaml");
  $("#suppression").value = load("polymail:suppression", "");
  $("#guess-domain").checked = !!load("polymail:options", {}).guess_from_domain;
  const campaign = load("polymail:campaign", "") || `campaign-${new Date().toISOString().slice(0, 10)}`;
  $("#campaign").value = campaign;
  loadCampaignLog();
  checkTemplate(true);
}

// ------------------------------------------------------------------ template editor
function showFile(name) {
  state.activeFile = name;
  document.querySelectorAll("#step-template .tab").forEach((t) => t.classList.toggle("active", t.dataset.file === name));
  $("#editor").value = state.template[name] || "";
}

document.querySelectorAll("#step-template .tab").forEach((tab) =>
  tab.addEventListener("click", () => showFile(tab.dataset.file)));

let saveTimer;
$("#editor").addEventListener("input", () => {
  state.template[state.activeFile] = $("#editor").value;
  clearTimeout(saveTimer);
  saveTimer = setTimeout(() => {
    setText("#template-status", store("polymail:template", state.template) ? "Saved in this browser." : "Too large to save in this browser.");
  }, 400);
});

$("#reset-template").addEventListener("click", async () => {
  if (!confirm("Replace your edited template with the built-in one?")) return;
  state.template = await api("/api/template/default");
  localStorage.removeItem("polymail:template");
  showFile(state.activeFile);
  checkTemplate();
});

function options() { return { guess_from_domain: $("#guess-domain").checked }; }

async function checkTemplate(quiet) {
  const list = $("#template-problems");
  list.replaceChildren();
  try {
    const info = await api("/api/template/check", { method: "POST", json: { template: state.template, options: options() } });
    state.languages = info.languages;
    fillSelect($("#preview-lang"), info.languages, "as chosen for the contact");
    setText("#template-status", `${info.name}: ${info.languages.length} languages (${info.languages.join(", ")}), default ${info.default_language}.`);
    info.problems.forEach((p) => list.append(el("li", p, "warn")));
    if (!info.problems.length && !quiet) list.append(el("li", "No problems found.", "ok"));
  } catch (err) {
    setText("#template-status", "");
    list.append(el("li", err.message, "bad"));
  }
}
$("#check-template").addEventListener("click", () => checkTemplate(false));
$("#guess-domain").addEventListener("change", () => store("polymail:options", options()));

function fillSelect(select, values, emptyLabel) {
  const current = select.value;
  select.replaceChildren(el("option", emptyLabel));
  select.firstChild.value = "";
  values.forEach((v) => { const o = el("option", v); o.value = v; select.append(o); });
  if (values.includes(current)) select.value = current;
}

// ------------------------------------------------------------------ import
$("#import-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const button = e.submitter || $("#import-form button");
  setText("#import-error", "");
  const files = $("#files").files;
  if (!files.length) return;
  const total = [...files].reduce((n, f) => n + f.size, 0);
  const limit = (state.config ? state.config.max_upload_mb : 4) * 1024 * 1024;
  if (total > limit) {
    setText("#import-error", `These files are ${(total / 1048576).toFixed(1)} MB; the limit per import is ${(limit / 1048576).toFixed(1)} MB. Split the list or save it as CSV, which is smaller.`);
    return;
  }
  const form = new FormData();
  [...files].forEach((f) => form.append("files", f, f.name));
  form.append("sheet", $("#sheet").value.trim());
  form.append("guess_from_domain", $("#guess-domain").checked ? "1" : "0");
  for (const k of ["yaml", "html", "text"]) form.append(`template_${k}`, state.template[k] || "");
  busy(button, true, "Importing…");
  try {
    const result = await api("/api/inspect", { method: "POST", form });
    state.contacts = result.contacts;
    renderImport(result);
  } catch (err) {
    setText("#import-error", err.message);
  } finally { busy(button, false); }
});

function stat(label, value, cls) {
  const box = el("div", null, "stat " + (cls || ""));
  box.append(el("b", value), el("span", label));
  return box;
}

function renderImport(result) {
  $("#import-result").hidden = false;
  $("#import-stats").replaceChildren(
    stat("contacts", result.contacts.length),
    stat("rejected", result.rejected.length, result.rejected.length ? "warn" : ""),
    stat("duplicates merged", result.merged_duplicates),
    stat("languages", Object.keys(result.plan).length));
  const plan = $("#plan");
  plan.replaceChildren();
  Object.entries(result.plan).forEach(([lang, n]) => plan.append(el("span", `${lang} · ${n}`, "chip")));
  setText("#rejected-summary", `${result.rejected.length} rejected rows`);
  $("#rejected-box").hidden = !result.rejected.length;
  const rej = $("#rejected");
  rej.replaceChildren();
  result.rejected.slice(0, 500).forEach((r) => rej.append(el("li", `${r.source}: ${r.reason}`)));
  const cols = $("#columns");
  cols.replaceChildren();
  Object.entries(result.columns).forEach(([file, mapping]) => {
    cols.append(el("h4", file));
    const ul = el("ul", null, "mapping");
    Object.entries(mapping).forEach(([col, field]) => ul.append(el("li", `${col} → ${field}`)));
    cols.append(ul);
  });
  fillSelect($("#lang-filter"), Object.keys(result.plan), "all languages");
  renderContacts();
  const select = $("#preview-contact");
  select.replaceChildren(el("option", "Sample (Jane Doe)"));
  select.firstChild.value = "";
  state.contacts.slice(0, 200).forEach((c, i) => {
    const o = el("option", `${c.email} (${c.chosen})`); o.value = String(i); select.append(o);
  });
  updateSendStats();
}

function renderContacts() {
  const filter = $("#lang-filter").value;
  const rows = state.contacts.filter((c) => !filter || c.chosen === filter);
  const body = $("#contacts-table tbody");
  body.replaceChildren();
  rows.slice(0, 500).forEach((c) => {
    const tr = el("tr");
    [c.email, [c.first_name, c.last_name].filter(Boolean).join(" "), c.company, c.language, c.country, c.chosen, c.reason]
      .forEach((v) => tr.append(el("td", v)));
    body.append(tr);
  });
  setText("#table-note", rows.length > 500 ? `Showing 500 of ${rows.length}.` : `${rows.length} contacts.`);
}
$("#lang-filter").addEventListener("change", renderContacts);

// ------------------------------------------------------------------ preview and test
function previewRequest() {
  const idx = $("#preview-contact").value;
  return {
    template: state.template, options: options(),
    language: $("#preview-lang").value || undefined,
    contact: idx === "" ? undefined : state.contacts[Number(idx)],
    campaign: $("#campaign").value.trim() || "preview",
  };
}

$("#preview-btn").addEventListener("click", async (e) => {
  const button = e.currentTarget;
  setText("#preview-error", "");
  busy(button, true, "Rendering…");
  try {
    const p = await api("/api/preview", { method: "POST", json: previewRequest() });
    $("#preview-out").hidden = false;
    const dl = $("#preview-headers");
    dl.replaceChildren();
    const rows = { ...p.headers, Preheader: p.preheader, "Language": `${p.language} (${p.reason})` };
    Object.entries(rows).forEach(([k, v]) => { if (v) dl.append(el("dt", k), el("dd", v)); });
    $("#preview-frame").srcdoc = p.html;   // sandboxed: no scripts, no access to this page
    setText("#preview-text", p.text);
    $("#preview-text").dir = p.direction;
  } catch (err) {
    setText("#preview-error", err.message);
  } finally { busy(button, false); }
});

document.querySelectorAll("#preview-out .tab").forEach((tab) => tab.addEventListener("click", () => {
  document.querySelectorAll("#preview-out .tab").forEach((t) => t.classList.toggle("active", t === tab));
  $("#preview-frame").hidden = tab.dataset.view !== "html";
  $("#preview-text").hidden = tab.dataset.view !== "text";
}));

$("#test-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const button = e.submitter || $("#test-form button");
  busy(button, true, "Sending…");
  setText("#test-status", "");
  try {
    const r = await api("/api/test", { method: "POST", json: { ...previewRequest(), to: $("#test-to").value } });
    setText("#test-status", `Sent to ${r.to} in ${r.language}. Check the inbox and the spam folder.`);
  } catch (err) {
    setText("#test-status", err.message);
  } finally { busy(button, false); }
});

// ------------------------------------------------------------------ campaign log
function campaignName() { return $("#campaign").value.trim(); }
function logKey() { return `polymail:log:${campaignName()}`; }

function loadCampaignLog() {
  state.log = load(logKey(), []);
  store("polymail:campaign", campaignName());
  renderLog();
  updateSendStats();
}
$("#campaign").addEventListener("change", loadCampaignLog);

function saveLog() {
  if (!store(logKey(), state.log)) {
    // Browser storage is full: keep only what resuming needs.
    const slim = state.log.filter((r) => r.status === "sent").map((r) => ({ email: r.email, status: "sent", campaign: r.campaign }));
    store(logKey(), slim);
  }
}

function sentSet() {
  return new Set(state.log.filter((r) => r.status === "sent").map((r) => lower(r.email)));
}
function suppressedSet() {
  return new Set($("#suppression").value.split(/[\s,;]+/).map(lower).filter((s) => s.includes("@")));
}
$("#suppression").addEventListener("input", () => { store("polymail:suppression", $("#suppression").value); updateSendStats(); });

function renderLog() {
  const body = $("#log-table tbody");
  body.replaceChildren();
  state.log.slice(-200).reverse().forEach((r) => {
    const tr = el("tr", null, "st-" + (r.status || "").replace(/[^a-z-]/g, ""));
    [String(r.timestamp || "").replace("T", " ").replace("+00:00", "Z"), r.email, r.language, r.status, r.error || r.language_reason]
      .forEach((v) => tr.append(el("td", v)));
    body.append(tr);
  });
}

function updateSendStats() {
  const sent = sentSet(), blocked = suppressedSet();
  const counts = {};
  state.log.forEach((r) => { counts[r.status] = (counts[r.status] || 0) + 1; });
  const remaining = state.contacts.filter((c) => !sent.has(lower(c.email)) && !blocked.has(lower(c.email))).length;
  const box = $("#send-stats");
  box.replaceChildren(stat("to send", remaining), stat("sent", counts.sent || 0, "good"),
    stat("dry run", counts["dry-run"] || 0), stat("failed", counts.failed || 0, counts.failed ? "bad" : ""),
    stat("skipped", (counts["skipped-suppressed"] || 0), ""));
  const total = state.contacts.length;
  $("#bar").style.width = total ? `${Math.round(100 * (total - remaining) / total)}%` : "0";
}

$("#download-log").addEventListener("click", () => {
  const quote = (v) => { const s = String(v ?? ""); return /[",\n\r]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s; };
  const csv = [LOG_FIELDS.join(","), ...state.log.map((r) => LOG_FIELDS.map((f) => quote(r[f])).join(","))].join("\r\n");
  const url = URL.createObjectURL(new Blob(["﻿" + csv], { type: "text/csv;charset=utf-8" }));
  const a = el("a"); a.href = url; a.download = `${campaignName() || "campaign"}-log.csv`; a.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
});

function parseCsv(text) {
  const rows = []; let row = [], field = "", quoted = false;
  for (let i = 0; i < text.length; i++) {
    const ch = text[i];
    if (quoted) {
      if (ch === '"' && text[i + 1] === '"') { field += '"'; i++; }
      else if (ch === '"') quoted = false;
      else field += ch;
    } else if (ch === '"') quoted = true;
    else if (ch === ",") { row.push(field); field = ""; }
    else if (ch === "\n" || ch === "\r") {
      if (ch === "\r" && text[i + 1] === "\n") i++;
      row.push(field); rows.push(row); row = []; field = "";
    } else field += ch;
  }
  if (field || row.length) { row.push(field); rows.push(row); }
  return rows;
}

$("#upload-log").addEventListener("change", async (e) => {
  const file = e.target.files[0];
  if (!file) return;
  const rows = parseCsv((await file.text()).replace(/^﻿/, ""));
  const header = rows.shift() || [];
  const added = rows.filter((r) => r.length >= header.length).map((r) => Object.fromEntries(header.map((h, i) => [h, r[i]])))
    .filter((r) => r.email && (!r.campaign || r.campaign === campaignName()));
  const known = new Set(state.log.map((r) => `${lower(r.email)}|${r.status}|${r.timestamp}`));
  added.forEach((r) => { if (!known.has(`${lower(r.email)}|${r.status}|${r.timestamp}`)) state.log.push(r); });
  saveLog(); renderLog(); updateSendStats();
  setText("#send-status", `Loaded ${added.length} log rows for “${campaignName()}”. Addresses marked sent will be skipped.`);
  e.target.value = "";
});

$("#clear-log").addEventListener("click", () => {
  if (!confirm(`Forget the progress of “${campaignName()}”? Addresses already sent would be emailed again on the next real send. Download the log first if you need it.`)) return;
  state.log = []; localStorage.removeItem(logKey()); renderLog(); updateSendStats();
});

$("#load-unsubscribed").addEventListener("click", async () => {
  try {
    const r = await api("/api/suppressed");
    const existing = suppressedSet();
    const add = r.emails.filter((e) => !existing.has(lower(e)));
    if (add.length) $("#suppression").value = ($("#suppression").value.trim() + "\n" + add.join("\n")).trim();
    store("polymail:suppression", $("#suppression").value);
    updateSendStats();
    setText("#send-status", `${add.length} new unsubscribed addresses added (${r.emails.length} in the database).`);
  } catch (err) { setText("#send-error", err.message); }
});

// ------------------------------------------------------------------ sending
$("#pause").addEventListener("click", () => {
  state.pauseRequested = true;
  setText("#send-status", "Pausing after the current batch…");
});

$("#start").addEventListener("click", async () => {
  setText("#send-error", "");
  const campaign = campaignName();
  if (!campaign) { setText("#send-error", "Give the campaign a name first."); return; }
  if (!state.contacts.length) { setText("#send-error", "Import contacts first (step 1)."); return; }
  const dryRun = $("#dry-run").checked;
  const sent = sentSet(), blocked = suppressedSet();
  const now = () => new Date().toISOString().replace(/\.\d+Z$/, "+00:00");
  // Suppressed addresses are logged here and never leave the browser.
  state.contacts.forEach((c) => {
    if (blocked.has(lower(c.email)) && !state.log.some((r) => lower(r.email) === lower(c.email) && r.status === "skipped-suppressed")) {
      state.log.push({ timestamp: now(), campaign, email: c.email, status: "skipped-suppressed", error: "on the do-not-email list", source: c.source });
    }
  });
  const queue = state.contacts.filter((c) => !sent.has(lower(c.email)) && !blocked.has(lower(c.email)))
    .map(({ chosen, reason, ...contact }) => contact);
  if (!queue.length) { saveLog(); renderLog(); updateSendStats(); setText("#send-status", "Nothing left to send in this campaign."); return; }

  if (!dryRun) {
    const typed = prompt(`Send ${queue.length} real emails for “${campaign}” from ${state.config.sender ? state.config.sender.from_email : "?"}?\n\nType SEND to confirm.`);
    if (typed !== "SEND") { setText("#send-status", "Not started."); return; }
  }

  state.sending = true; state.pauseRequested = false;
  $("#start").hidden = true; $("#pause").hidden = false; $("#campaign").disabled = true; $("#dry-run").disabled = true;
  const batchSize = Math.max(1, state.config.batch_size || 20);
  const gapMs = dryRun || !state.config.rate_per_minute ? 0 : 60000 / state.config.rate_per_minute;
  let done = 0;
  try {
    while (queue.length && !state.pauseRequested) {
      const batch = queue.slice(0, batchSize);
      setText("#send-status", `${dryRun ? "Dry run" : "Sending"}: ${done} done, ${queue.length} to go…`);
      let r;
      try {
        r = await api("/api/send", { method: "POST", json: { campaign, dry_run: dryRun, contacts: batch, template: state.template, options: options() } });
      } catch (err) {
        if (err.network || err.unknownOutcome) {
          throw new Error(`${err.message} Some emails of the last batch may have gone out. Check your mailbox's Sent folder before pressing Start again (up to ${batch.length} addresses from ${batch[0].email}).`);
        }
        throw err;
      }
      r.results.forEach((row) => state.log.push(row));
      queue.splice(0, r.processed);
      done += r.processed;
      saveLog(); renderLog(); updateSendStats();
      if (r.stopped) throw new Error(`Stopped: ${r.stopped}`);
      if (queue.length && gapMs) await sleep(gapMs);
    }
    setText("#send-status", queue.length ? `Paused. ${queue.length} left; press Start to continue.` :
      `${dryRun ? "Dry run finished: every email was built, none was sent." : "Finished."} Download the log to keep a copy.`);
  } catch (err) {
    setText("#send-error", err.message);
    setText("#send-status", `Paused with ${queue.length} left.`);
  } finally {
    state.sending = false;
    $("#start").hidden = false; $("#pause").hidden = true; $("#campaign").disabled = false; $("#dry-run").disabled = false;
    $("#start").textContent = queue.length ? "Continue" : "Start";
  }
});

window.addEventListener("beforeunload", (e) => { if (state.sending) { e.preventDefault(); e.returnValue = ""; } });

boot();
