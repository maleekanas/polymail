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
  const senderToken = savedSenderToken();
  if (senderToken) headers["X-Polymail-Sender"] = senderToken;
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
  applyConfig(await api("/api/config"), true);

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

function applyConfig(c, fillForm) {
  if (c.saved_unreadable) storeSenderToken("", false);  // made with an old SECRET_KEY: ask for the settings again
  state.config = c;
  const ready = !!(c.sender && c.smtp && c.smtp.host);
  const line = $("#sender-line");
  line.textContent = c.sender ? `From ${c.sender.from_name ? c.sender.from_name + " · " : ""}${c.sender.from_email}`
    + (c.smtp && c.smtp.host ? ` via ${c.smtp.host}` : " · no SMTP server") : "Sender not configured: set it up";
  line.classList.toggle("missing", !ready);
  setText("#sender-summary", ready ? `${c.sender.from_email} via ${c.smtp.host}` : "not set up yet");
  if (fillForm) {
    fillSenderForm(c.setup);
    if (!ready) $("#step-sender").open = true;
  }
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
}

// ------------------------------------------------------------------ sender settings
// Server details per provider. "help" lines are shown under the provider; "user" and "pass" label the fields.
const PROVIDERS = [
  { id: "", label: "Choose your email provider…" },
  { id: "gmail", label: "Gmail / Google Workspace", host: "smtp.gmail.com", port: 587, security: "starttls", rate: 20,
    user: "Your full Gmail address", pass: "App password (16 letters)", sameUser: true,
    help: ["Turn on 2-Step Verification for the Google account.",
      "Create an App password: Google Account › Security › 2-Step Verification › App passwords. Paste it below (spaces don't matter).",
      "The From address must be this Gmail address or an alias added under Gmail Settings › Accounts › Send mail as.",
      "Gmail sends to about 500 people a day (Google Workspace: 2,000). Larger lists need a sending service."],
    link: "https://myaccount.google.com/apppasswords" },
  { id: "outlook", label: "Outlook.com / Hotmail / Live", host: "smtp-mail.outlook.com", port: 587, security: "starttls", rate: 10,
    user: "Your full Outlook.com address", pass: "Password or app password", sameUser: true,
    help: ["If your account has two-step verification, create an app password at account.microsoft.com › Security.",
      "Microsoft is turning off password sign-in for SMTP on personal accounts. If Test connection says the login was refused, send through a service such as Brevo or SendGrid with your own domain.",
      "Outlook.com allows about 300 recipients a day."],
    link: "https://account.microsoft.com/security" },
  { id: "m365", label: "Microsoft 365 (work or school), password", host: "smtp.office365.com", port: 587, security: "starttls", rate: 30,
    user: "Your work email address", pass: "Password or app password", sameUser: true,
    help: ["An admin must allow Authenticated SMTP for the mailbox: Microsoft 365 admin center › Users › the user › Mail › Manage email apps.",
      "Microsoft is retiring password sign-in for SMTP. If the login is refused with \"basic authentication is disabled\", use \"Microsoft 365 (OAuth)\" below.",
      "The From address must be this mailbox or one it has Send As rights for. Limit: 10,000 recipients a day, 30 messages a minute."] },
  { id: "m365-oauth", label: "Microsoft 365 (OAuth, no password)", host: "smtp.office365.com", port: 587, security: "starttls", rate: 30,
    auth: "oauth2-microsoft", user: "Mailbox address to send from", sameUser: true,
    help: ["Entra admin center › App registrations › New registration. Copy the Application (client) ID and Directory (tenant) ID.",
      "API permissions › Add › APIs my organization uses › Office 365 Exchange Online › Application permissions › SMTP.SendAsApp. Grant admin consent.",
      "Certificates & secrets › New client secret. Paste its Value below.",
      "In Exchange Online PowerShell: New-ServicePrincipal -AppId <client ID> -ObjectId <object ID from Enterprise applications>, then Add-MailboxPermission -Identity <mailbox> -User <that service principal> -AccessRights FullAccess.",
      "Authenticated SMTP must be allowed for the mailbox."],
    link: "https://learn.microsoft.com/exchange/client-developer/legacy-protocols/how-to-authenticate-an-imap-pop-smtp-application-by-using-oauth" },
  { id: "yahoo", label: "Yahoo Mail", host: "smtp.mail.yahoo.com", port: 465, security: "ssl", rate: 10,
    user: "Your full Yahoo address", pass: "App password", sameUser: true,
    help: ["Yahoo Account Security › Generate app password. Your normal password will not work."] },
  { id: "icloud", label: "iCloud Mail", host: "smtp.mail.me.com", port: 587, security: "starttls", rate: 10,
    user: "Your iCloud email address", pass: "App-specific password", sameUser: true,
    help: ["appleid.apple.com › Sign-In and Security › App-Specific Passwords."] },
  { id: "zoho", label: "Zoho Mail", host: "smtp.zoho.com", port: 465, security: "ssl", rate: 20,
    user: "Your Zoho email address", pass: "Password or app password", sameUser: true,
    help: ["EU accounts use smtp.zoho.eu, India smtp.zoho.in. With two-factor sign-in, create an app password in Zoho Accounts › Security."] },
  { id: "sendgrid", label: "SendGrid", host: "smtp.sendgrid.net", port: 587, security: "starttls", rate: 60,
    user: "Username (the word apikey)", pass: "API key", fixedUser: "apikey",
    help: ["Settings › API Keys › Create (Mail Send permission). The username is literally apikey.",
      "Verify your sender or authenticate your domain in SendGrid first."] },
  { id: "brevo", label: "Brevo (Sendinblue)", host: "smtp-relay.brevo.com", port: 587, security: "starttls", rate: 60,
    user: "SMTP login (from Brevo)", pass: "SMTP key",
    help: ["Brevo › SMTP & API › SMTP: copy the login and generate an SMTP key. Add and verify your sender or domain."] },
  { id: "mailgun", label: "Mailgun", host: "smtp.mailgun.org", port: 587, security: "starttls", rate: 60,
    user: "SMTP user (e.g. postmaster@mg.yourdomain.com)", pass: "SMTP password",
    help: ["Sending › Domain settings › SMTP credentials. EU region: smtp.eu.mailgun.org."] },
  { id: "ses", label: "Amazon SES", host: "email-smtp.us-east-1.amazonaws.com", port: 587, security: "starttls", rate: 60,
    user: "SMTP username", pass: "SMTP password",
    help: ["SES console › SMTP settings › Create SMTP credentials (these are not your AWS access keys).",
      "Change us-east-1 in the server name to your SES region. Verify your domain and leave the sandbox to email anyone."] },
  { id: "postmark", label: "Postmark", host: "smtp.postmarkapp.com", port: 587, security: "starttls", rate: 60,
    user: "Server API token", pass: "Server API token (again)",
    help: ["Use the server's API token as both username and password. Postmark is for one-to-one mail; use a Broadcast stream for campaigns."] },
  { id: "custom", label: "Other provider (enter server details)", rate: 30,
    help: ["Find the SMTP server, port and security in your provider's help pages. Port 587 uses STARTTLS, port 465 SSL/TLS. Port 25 is usually blocked on Vercel."] },
];
const SENDER_KEY = "polymail:sender-token";
const senderForm = () => $("#sender-form");
const field = (name) => senderForm().elements[name];

function savedSenderToken() {
  try { return sessionStorage.getItem(SENDER_KEY) || localStorage.getItem(SENDER_KEY) || ""; } catch { return ""; }
}
function storeSenderToken(token, remember) {
  try {
    localStorage.removeItem(SENDER_KEY); sessionStorage.removeItem(SENDER_KEY);
    if (token) (remember ? localStorage : sessionStorage).setItem(SENDER_KEY, token);
  } catch { /* storage blocked: settings last until the page is closed */ }
}

function providerById(id) { return PROVIDERS.find((p) => p.id === id) || PROVIDERS[0]; }
function guessProvider(host) {
  const found = PROVIDERS.find((p) => p.host && p.host === host);
  return found ? found.id : (host ? "custom" : "");
}

function initSenderForm() {
  const select = $("#provider");
  PROVIDERS.forEach((p) => { const o = el("option", p.label); o.value = p.id; select.append(o); });
  select.addEventListener("change", () => applyProvider(true));
  $("#smtp-auth").addEventListener("change", updateAuthFields);
  field("from_email").addEventListener("input", syncUsername);
  field("smtp_security").addEventListener("change", () => {
    const port = field("smtp_port");
    if (!port.value || port.value === "587" || port.value === "465") port.value = field("smtp_security").value === "ssl" ? "465" : "587";
  });
  $("#sender-line").addEventListener("click", () => { $("#step-sender").open = true; $("#step-sender").scrollIntoView({ behavior: "smooth" }); });
  $("#sender-remember").checked = (() => { try { return !sessionStorage.getItem(SENDER_KEY); } catch { return true; } })();
}

function applyProvider(fill) {
  const p = providerById($("#provider").value);
  const help = $("#provider-help");
  help.replaceChildren();
  if (p.help) {
    const ol = el("ol");
    p.help.forEach((line) => ol.append(el("li", line)));
    help.append(ol);
    if (p.link) { const a = el("a", "Open the provider's page ↗"); a.href = p.link; a.target = "_blank"; a.rel = "noopener noreferrer"; help.append(a); }
  }
  setText("#username-label", p.user || "Username");
  setText("#password-label", p.pass || "Password");
  if (fill && p.id) {
    if (p.host !== undefined) field("smtp_host").value = p.host;
    if (p.port) field("smtp_port").value = p.port;
    if (p.security) field("smtp_security").value = p.security;
    field("smtp_auth").value = p.auth || "password";
    if (p.rate && !field("rate_per_minute").value) field("rate_per_minute").value = p.rate;
    if (p.fixedUser) field("smtp_username").value = p.fixedUser;
    else if (p.sameUser) field("smtp_username").value = field("from_email").value;
    else if (field("smtp_username").value === "apikey") field("smtp_username").value = "";
    if (p.id === "custom") field("smtp_host").focus();
  }
  updateAuthFields();
}

function syncUsername() {
  const p = providerById($("#provider").value);
  const user = field("smtp_username");
  if (p.sameUser && (!user.value || user.dataset.synced === "1")) { user.value = field("from_email").value; user.dataset.synced = "1"; }
}

function updateAuthFields() {
  const oauth = field("smtp_auth").value === "oauth2-microsoft";
  $("#oauth-fields").hidden = !oauth;
  $("#password-fields").hidden = oauth;
}

function fillSenderForm(setup) {
  if (!setup) return;
  const f = setup.form || {};
  ["from_email", "from_name", "reply_to", "sender_company", "sender_title", "sender_phone", "sender_address",
    "smtp_host", "smtp_port", "smtp_username", "ms_tenant_id", "ms_client_id", "rate_per_minute"].forEach((name) => {
    field(name).value = f[name] || "";
  });
  field("smtp_security").value = f.smtp_security === "ssl" ? "ssl" : "starttls";
  field("smtp_auth").value = f.smtp_auth === "oauth2-microsoft" ? "oauth2-microsoft" : "password";
  field("smtp_password").value = ""; field("ms_client_secret").value = "";
  field("smtp_password").placeholder = f.smtp_password_set ? "saved (leave empty to keep)" : "";
  field("ms_client_secret").placeholder = f.ms_client_secret_set ? "saved (leave empty to keep)" : "";
  $("#provider").value = f.provider || guessProvider(f.smtp_host);
  if (f.smtp_auth === "oauth2-microsoft" && f.smtp_host === "smtp.office365.com") $("#provider").value = "m365-oauth";
  field("smtp_username").dataset.synced = field("smtp_username").value && field("smtp_username").value === field("from_email").value ? "1" : "";
  applyProvider(false);
  const note = $("#sender-source");
  const notes = [];
  if (setup.smtp_source === "server") notes.push("The SMTP server comes from the Vercel environment variables. Enter a server here to use another one from this browser.");
  if (setup.sender_source === "server" && setup.smtp_source !== "browser") notes.push("The From address comes from the Vercel environment variables.");
  note.textContent = notes.join(" ");
  note.hidden = !notes.length;
}

function senderProfile() {
  const data = {};
  for (const element of senderForm().elements) {
    if (element.name) data[element.name] = element.value;
  }
  // The server details belong to the environment variables when nothing SMTP-related was typed here.
  if (!data.smtp_host.trim()) {
    ["smtp_port", "smtp_username", "smtp_password", "ms_tenant_id", "ms_client_id", "ms_client_secret"].forEach((k) => { data[k] = ""; });
    data.smtp_security = ""; data.smtp_auth = "";
  }
  if (state.config && state.config.setup && state.config.setup.smtp_source === "server" && data.smtp_host === state.config.setup.form.smtp_host) {
    // Unchanged server-side SMTP: keep using the environment variables instead of copying them into the browser.
    ["smtp_host", "smtp_port", "smtp_username", "smtp_password", "ms_tenant_id", "ms_client_id", "ms_client_secret", "smtp_security", "smtp_auth"].forEach((k) => { data[k] = ""; });
  }
  if (state.config && state.config.setup && state.config.setup.sender_source === "server") {
    const form = state.config.setup.form;
    ["from_email", "from_name", "reply_to", "sender_company", "sender_title", "sender_phone", "sender_address", "rate_per_minute"]
      .forEach((k) => { if (data[k] === (form[k] || "")) data[k] = ""; });
  }
  return data;
}

function senderStatus(text, kind) {
  const s = $("#sender-status");
  s.textContent = text || ""; s.className = kind || "";
}

$("#sender-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const button = e.submitter || $("#sender-form button.primary");
  setText("#sender-error", ""); senderStatus("");
  busy(button, true, "Saving…");
  try {
    const r = await api("/api/sender", { method: "POST", json: { profile: senderProfile() } });
    storeSenderToken(r.token, $("#sender-remember").checked);
    applyConfig(r.config, true);
    $("#step-sender").open = true;
    const ready = r.config.sender && r.config.smtp && r.config.smtp.host;
    senderStatus(ready ? "Saved. Use Test connection, then send yourself a test email in step 3."
      : "Saved. Add the missing details listed at the top before sending.", ready ? "ok" : "warn");
  } catch (err) {
    setText("#sender-error", err.message);
  } finally { busy(button, false); }
});

$("#sender-verify").addEventListener("click", async (e) => {
  const button = e.currentTarget;
  setText("#sender-error", ""); senderStatus("");
  busy(button, true, "Connecting…");
  try {
    const r = await api("/api/sender/verify", { method: "POST", json: { profile: senderProfile() } });
    senderStatus(r.message + (r.warning ? " Note: " + r.warning : "") + " Click Save to keep these settings.", r.warning ? "warn" : "ok");
  } catch (err) {
    setText("#sender-error", err.message.replace(" | ", "\n\n"));
  } finally { busy(button, false); }
});

$("#sender-forget").addEventListener("click", async () => {
  if (!confirm("Forget the sender settings saved in this browser?")) return;
  storeSenderToken("", false);
  setText("#sender-error", "");
  applyConfig(await api("/api/config"), true);
  senderStatus("Forgotten. Settings from the Vercel environment variables, if any, are used.", "warn");
});

initSenderForm();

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
