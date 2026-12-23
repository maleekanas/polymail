// Polymail web interface. No framework, no build step.
// Everything that comes from contact files or templates is inserted with textContent, never innerHTML.
"use strict";

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];
const LOG_FIELDS = ["timestamp", "campaign", "email", "language", "language_reason", "status",
  "attempts", "message_id", "error", "bounce", "source"];

const state = {
  config: null,
  template: { yaml: "", html: "", text: "" },
  model: null,          // template.yaml as an object, edited by the studio
  info: null,           // last /api/template/check answer
  lang: "",             // language open in the Content tab
  activeFile: "yaml",
  contacts: [],
  columns: [],          // extra columns of the imported files
  log: [],              // rows of the current campaign
  sending: false,
  pauseRequested: false,
  lastField: null,      // the text field a variable chip inserts into
  device: "desktop",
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
function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
  use.setAttribute("href", `#i-${name}`);
  svg.append(use);
  return svg;
}
function setText(sel, text) { $(sel).textContent = text || ""; }
function store(key, value) {
  try { localStorage.setItem(key, JSON.stringify(value)); return true; } catch { return false; }
}
function load(key, fallback) {
  try { const v = localStorage.getItem(key); return v === null ? fallback : JSON.parse(v); } catch { return fallback; }
}
function busy(button, on, label) {
  if (on) { button.dataset.html = button.innerHTML; button.textContent = label || "Working…"; button.disabled = true; }
  else { if (button.dataset.html !== undefined) button.innerHTML = button.dataset.html; button.disabled = false; }
}
function debounce(fn, ms) {
  let t;
  return (...args) => { clearTimeout(t); t = setTimeout(() => fn(...args), ms); };
}
function toast(message, kind) {
  const t = el("div", message, "toast " + (kind || ""));
  $("#toasts").append(t);
  setTimeout(() => t.remove(), kind === "bad" ? 7000 : 3800);
}
function status(sel, text, kind) {
  const s = $(sel);
  s.textContent = text || ""; s.className = "small status " + (kind || "");
}
function download(name, content, type) {
  const url = URL.createObjectURL(new Blob([content], { type }));
  const a = el("a"); a.href = url; a.download = name; a.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const lower = (s) => String(s || "").trim().toLowerCase();
const plural = (n, one, many) => `${n} ${n === 1 ? one : (many || one + "s")}`;

let languageNames = null;
try { languageNames = new Intl.DisplayNames(["en"], { type: "language" }); } catch { /* old browser */ }
function langName(code) {
  try { return (languageNames && languageNames.of(code)) || code; } catch { return code; }
}

// ------------------------------------------------------------------ theme (light / dark)
const THEME_KEY = "polymail:theme";
function applyTheme(mode) {
  if (mode === "light" || mode === "dark") document.documentElement.dataset.theme = mode;
  else delete document.documentElement.dataset.theme;
  setText("#theme-label", `Theme: ${mode || "auto"}`);
}
applyTheme(load(THEME_KEY, ""));
$("#theme-toggle").addEventListener("click", () => {
  const next = { "": "light", light: "dark", dark: "" }[load(THEME_KEY, "")] ?? "";
  store(THEME_KEY, next); applyTheme(next);
});

// ------------------------------------------------------------------ sign in and navigation
function showLogin(message) {
  $("#app").hidden = true; $("#landing").hidden = false;
  document.title = "Polymail · Multilingual email campaigns";
  setText("#login-error", message || "");
}

function focusSignin() {
  setTimeout(() => $("#password").focus({ preventScroll: true }), 350);
}
$$(".js-signin").forEach((a) => a.addEventListener("click", focusSignin));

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
    setText("#login-error", "");
    await startApp();
  } catch (err) {
    setText("#login-error", err.message);
    const card = $("#login-form");
    card.classList.remove("shake"); void card.offsetWidth; card.classList.add("shake");
  } finally { busy(button, false); }
});

$("#logout").addEventListener("click", async () => {
  try { await api("/api/logout", { method: "POST" }); } finally { showLogin(); history.replaceState(null, "", "#top"); window.scrollTo(0, 0); }
});

const VIEWS = {
  overview: ["Overview", "Your campaign at a glance."],
  sender: ["Sender", "Who the emails come from and the email server that sends them."],
  contacts: ["Contacts", "Import the people to email. Each one gets the best language of your template."],
  segments: ["Segments", "Target the right people with rules on attributes, behaviour and engagement, or let AI build them."],
  studio: ["Template studio", "Write every language, design the email and check it live."],
  deliverability: ["Deliverability", "Protect inbox placement: authenticate your domain, clean the list and check the content."],
  send: ["Send", "Dry-run, then send in batches. You can pause and continue at any time."],
};

function route() {
  if ($("#app").hidden) return;
  let name = location.hash.slice(1);
  if (!VIEWS[name]) name = "overview";
  $$(".view").forEach((v) => { v.hidden = v.dataset.view !== name; });
  $$(".side-nav a").forEach((a) => a.classList.toggle("active", a.dataset.nav === name));
  setText("#page-title", VIEWS[name][0]);
  setText("#page-sub", VIEWS[name][1]);
  document.title = `${VIEWS[name][0]} · Polymail`;
  $("#app").classList.remove("nav-open");
  if (name === "studio") refreshPreview();
  if (name === "overview") refreshOverview();
  if (name === "deliverability") renderDeliverability();
  if (name === "segments") renderSegments();
  window.scrollTo(0, 0);
}
window.addEventListener("hashchange", route);
$("#menu-btn").addEventListener("click", () => $("#app").classList.toggle("nav-open"));
$("#scrim").addEventListener("click", () => $("#app").classList.remove("nav-open"));

async function startApp() {
  $("#landing").hidden = true; $("#app").hidden = false;
  applyConfig(await api("/api/config"), true);

  const saved = load("polymail:template", null);
  if (saved && (saved.yaml || saved.html)) { state.template = saved; }
  else { state.template = await api("/api/template/default"); }
  await parseYaml(true);
  $("#suppression").value = load("polymail:suppression", "");
  $("#guess-domain").checked = !!load("polymail:options", {}).guess_from_domain;
  $("#campaign").value = load("polymail:campaign", "") || `campaign-${new Date().toISOString().slice(0, 10)}`;
  fillAudience();
  badge("#nav-segments", state.segments.length ? String(state.segments.length) : "");
  loadCampaignLog();
  if (!VIEWS[location.hash.slice(1)]) history.replaceState(null, "", "#overview");
  route();
  checkTemplate(true);
}

function applyConfig(c, fillForm) {
  if (c.saved_unreadable) storeSenderToken("", false);  // made with an old SECRET_KEY: ask for the settings again
  state.config = c;
  const ready = senderReady();
  const line = $("#sender-line");
  line.textContent = c.sender ? `${c.sender.from_name ? c.sender.from_name + " · " : ""}${c.sender.from_email}`
    + (c.smtp && c.smtp.host ? ` via ${c.smtp.host}` : " · no SMTP server") : "Sender not set up";
  line.classList.toggle("missing", !ready);
  if (fillForm) fillSenderForm(c.setup);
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
  refreshOverview();
}
function senderReady() {
  const c = state.config;
  return !!(c && c.sender && c.smtp && c.smtp.host);
}

// ------------------------------------------------------------------ overview and badges
function badge(sel, text, kind) {
  const b = $(sel);
  b.textContent = text || ""; b.className = "badge " + (kind || "");
}
function card(sel, done, text, go) {
  const c = $(sel);
  c.classList.toggle("done", !!done);
  $("p", c).textContent = text;
  if (go) $(".go", c).textContent = go;
}
function refreshOverview() {
  if (!state.config) return;
  const c = state.config;
  const sender = senderReady();
  card("#ov-sender", sender, sender ? `${c.sender.from_email} via ${c.smtp.host}`
    : (c.sender ? "Add the email server (SMTP) that sends your emails." : "Add your From address and email server."),
  sender ? "Edit →" : "Set up →");
  badge("#nav-sender", sender ? "✓" : "set up", sender ? "ok" : "todo");

  const langs = new Set(state.contacts.map((x) => x.chosen));
  card("#ov-contacts", state.contacts.length > 0, state.contacts.length
    ? `${plural(state.contacts.length, "contact")} in ${plural(langs.size, "language")}.` : "Import a CSV, Excel or vCard file.",
  state.contacts.length ? "Review →" : "Import →");
  badge("#nav-contacts", state.contacts.length ? String(state.contacts.length) : "");

  const m = state.model;
  const tplOk = !!(state.info && m);
  card("#ov-studio", tplOk, m ? `${m.name || "Untitled template"} · ${plural(Object.keys(m.translations).length, "language")}`
    + (state.info && state.info.problems.length ? ` · ${plural(state.info.problems.length, "note")}` : "") : "Choose a template.");
  badge("#nav-studio", m ? String(Object.keys(m.translations).length) : "");

  const sent = sentSet().size;
  const remaining = remainingCount();
  const finished = state.contacts.length > 0 && remaining === 0 && sent > 0;
  card("#ov-send", finished, sent ? `${sent} sent in “${campaignName()}”${remaining ? `, ${remaining} to go` : ""}.`
    : "Run a dry run, then send for real.", finished ? "See the log →" : "Go to sending →");
  badge("#nav-send", sent ? String(sent) : "");

  const done = [sender, state.contacts.length > 0, tplOk, finished].filter(Boolean).length;
  setText("#ring-text", `${done}/4`);
  $("#ring-fg").style.strokeDasharray = `${done * 25} 100`;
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
  $("#sender-line").addEventListener("click", () => { location.hash = "#sender"; });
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

$("#sender-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const button = e.submitter || $("#sender-form button.btn-primary");
  setText("#sender-error", ""); status("#sender-status", "");
  busy(button, true, "Saving…");
  try {
    const r = await api("/api/sender", { method: "POST", json: { profile: senderProfile() } });
    storeSenderToken(r.token, $("#sender-remember").checked);
    applyConfig(r.config, true);
    const ready = senderReady();
    status("#sender-status", ready ? "Saved. Next: send yourself a test from the Template studio."
      : "Saved. Add the missing details listed at the top before sending.", ready ? "ok" : "warn");
    toast(ready ? "Sender settings saved" : "Saved, but some details are missing", ready ? "" : "warn");
    refreshPreview();
  } catch (err) {
    setText("#sender-error", err.message);
  } finally { busy(button, false); }
});

$("#sender-verify").addEventListener("click", async (e) => {
  const button = e.currentTarget;
  setText("#sender-error", ""); status("#sender-status", "");
  busy(button, true, "Connecting…");
  try {
    const r = await api("/api/sender/verify", { method: "POST", json: { profile: senderProfile() } });
    status("#sender-status", r.message + (r.warning ? " Note: " + r.warning : "") + " Click Save settings to keep them.", r.warning ? "warn" : "ok");
  } catch (err) {
    setText("#sender-error", err.message.replace(" | ", "\n\n"));
  } finally { busy(button, false); }
});

$("#sender-forget").addEventListener("click", async () => {
  if (!confirm("Forget the sender settings saved in this browser?")) return;
  storeSenderToken("", false);
  setText("#sender-error", "");
  applyConfig(await api("/api/config"), true);
  status("#sender-status", "Forgotten. Settings from the Vercel environment variables, if any, are used.", "warn");
});

initSenderForm();

// ------------------------------------------------------------------ contacts
const STANDARD_COLUMNS = new Set(["email", "first_name", "last_name", "full_name", "company", "country", "title",
  "language", "source", "chosen", "reason"]);

async function importFiles() {
  setText("#import-error", "");
  const files = $("#files").files;
  if (!files.length) { setText("#import-error", "Choose at least one contact file."); return; }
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
  const button = $("#import-form button[type=submit]");
  busy(button, true, "Importing…");
  try {
    const result = await api("/api/inspect", { method: "POST", form });
    state.contacts = result.contacts;
    renderImport(result);
    state.suggestions = []; $("#ai-suggestions").replaceChildren();
    updateSendStats();
    toast(`${plural(result.contacts.length, "contact")} imported`);
  } catch (err) {
    setText("#import-error", err.message);
  } finally { busy(button, false); }
}

$("#import-form").addEventListener("submit", (e) => { e.preventDefault(); importFiles(); });
$("#files").addEventListener("change", () => {
  setText("#file-names", [...$("#files").files].map((f) => f.name).join(", "));
  if ($("#files").files.length) importFiles();
});
const dropzone = $("#import-form");
["dragenter", "dragover"].forEach((t) => dropzone.addEventListener(t, (e) => { e.preventDefault(); dropzone.classList.add("over"); }));
["dragleave", "drop"].forEach((t) => dropzone.addEventListener(t, () => dropzone.classList.remove("over")));
dropzone.addEventListener("drop", (e) => {
  e.preventDefault();
  if (!e.dataTransfer || !e.dataTransfer.files.length) return;
  $("#files").files = e.dataTransfer.files;
  setText("#file-names", [...e.dataTransfer.files].map((f) => f.name).join(", "));
  importFiles();
});

function stat(label, value, cls) {
  const box = el("div", null, "stat " + (cls || ""));
  box.append(el("b", value), el("span", label));
  return box;
}

function renderImport(result) {
  $("#import-result").hidden = false;
  $("#import-stats").replaceChildren(
    stat("contacts", result.contacts.length, "good"),
    stat("rejected rows", result.rejected.length, result.rejected.length ? "warn" : ""),
    stat("duplicates merged", result.merged_duplicates),
    stat("languages", Object.keys(result.plan).length));
  const plan = $("#plan");
  plan.replaceChildren();
  const total = result.contacts.length || 1;
  Object.entries(result.plan).forEach(([lang, n]) => {
    const row = el("div", null, "plan-row");
    const track = el("div", null, "plan-track");
    const fill = el("i"); fill.style.width = `${Math.max(2, Math.round(100 * n / total))}%`;
    track.append(fill);
    const name = el("b", lang); name.title = langName(lang);
    row.append(name, track, el("span", `${n} · ${Math.round(100 * n / total)}%`));
    plan.append(row);
  });
  setText("#rejected-summary", `${plural(result.rejected.length, "rejected row")}`);
  $("#rejected-box").hidden = !result.rejected.length;
  const rej = $("#rejected");
  rej.replaceChildren();
  result.rejected.slice(0, 500).forEach((r) => rej.append(el("li", `${r.source}: ${r.reason}`)));
  const cols = $("#columns");
  cols.replaceChildren();
  const extra = new Set();
  Object.entries(result.columns).forEach(([file, mapping]) => {
    cols.append(el("h4", file));
    const ul = el("ul", null, "mapping");
    Object.entries(mapping).forEach(([col, f]) => { ul.append(el("li", `${col} → ${f}`)); if (!STANDARD_COLUMNS.has(f)) extra.add(f); });
    cols.append(ul);
  });
  state.columns = [...extra].filter((c) => /^[A-Za-z_][A-Za-z0-9_]*$/.test(c));
  fillSelect($("#lang-filter"), Object.keys(result.plan), "All languages");
  renderContacts();
  const select = $("#preview-contact");
  select.replaceChildren(el("option", "Sample contact (Jane Doe)"));
  select.firstChild.value = "";
  state.contacts.slice(0, 200).forEach((c, i) => {
    const o = el("option", `${c.email} (${c.chosen})`); o.value = String(i); select.append(o);
  });
  renderVarChips();
  updateSendStats();
  refreshOverview();
}

function renderContacts() {
  const filter = $("#lang-filter").value;
  const q = lower($("#contact-search").value);
  const rows = state.contacts.filter((c) => (!filter || c.chosen === filter)
    && (!q || [c.email, c.first_name, c.last_name, c.company, c.country].some((v) => lower(v).includes(q))));
  const body = $("#contacts-table tbody");
  body.replaceChildren();
  rows.slice(0, 500).forEach((c) => {
    const tr = el("tr");
    [c.email, [c.first_name, c.last_name].filter(Boolean).join(" "), c.company, c.language, c.country].forEach((v) => tr.append(el("td", v)));
    const td = el("td"); td.append(el("span", c.chosen, "lang-tag")); tr.append(td);
    tr.append(el("td", c.reason));
    body.append(tr);
  });
  setText("#table-note", rows.length > 500 ? `Showing 500 of ${rows.length}.` : plural(rows.length, "contact") + ".");
}
$("#lang-filter").addEventListener("change", renderContacts);
$("#contact-search").addEventListener("input", debounce(renderContacts, 150));

function fillSelect(select, values, emptyLabel, labeller) {
  const current = select.value;
  select.replaceChildren(el("option", emptyLabel));
  select.firstChild.value = "";
  values.forEach((v) => { const o = el("option", labeller ? labeller(v) : v); o.value = v; select.append(o); });
  if (values.includes(current)) select.value = current;
}
function options() { return { guess_from_domain: $("#guess-domain").checked }; }
$("#guess-domain").addEventListener("change", () => store("polymail:options", options()));

// ------------------------------------------------------------------ template studio: model <-> files
const FIELDS = [
  { key: "subject", label: "Subject line", hint: "Best under 60 characters", max: 60 },
  { key: "preheader", label: "Preview text", hint: "Shown after the subject in most inboxes", max: 110 },
  { key: "headline", label: "Headline", hint: "Optional big title at the top" },
  { key: "greeting", label: "Greeting", hint: "e.g. Hi {{ first_name }}," },
  { key: "body", label: "Message", hint: "A blank line starts a new paragraph", area: true },
  { key: "cta_label", label: "Button text", hint: "Empty: no button. Link: cta_url below" },
  { key: "ps", label: "P.S.", hint: "Optional line after the signature" },
  { key: "signoff", label: "Sign-off", hint: "e.g. Best regards," },
  { key: "footer_reason", label: "Why they receive this", hint: "Shown in the footer" },
  { key: "unsubscribe_label", label: "Unsubscribe link text" },
];
const KNOWN = new Set(FIELDS.map((f) => f.key));
const SPAM_WORDS = ["free", "guarantee", "guaranteed", "act now", "100%", "risk-free", "risk free", "winner", "cash",
  "urgent", "click here", "buy now", "limited time", "no obligation", "earn money", "$$$", "credit card", "congratulations"];
const ADD_LANGS = ["en", "fr", "es", "de", "it", "pt", "pt-BR", "nl", "sv", "da", "nb", "fi", "pl", "cs", "ro", "hu", "el",
  "tr", "ru", "uk", "ar", "he", "fa", "hi", "zh-Hans", "zh-Hant", "ja", "ko", "id", "vi", "th"];
const THEMES = [
  { id: "classic", label: "Classic" }, { id: "banner", label: "Banner" },
  { id: "card", label: "Card" }, { id: "minimal", label: "Minimal" },
];
const PALETTES = [
  { brand: "#2563eb", background: "#f4f5f7" }, { brand: "#4f46e5", background: "#eef2ff" },
  { brand: "#7c3aed", background: "#f5f3ff" }, { brand: "#db2777", background: "#fdf2f8" },
  { brand: "#dc2626", background: "#fef2f2" }, { brand: "#ea580c", background: "#fff7ed" },
  { brand: "#0f766e", background: "#ecfdf5" }, { brand: "#0891b2", background: "#ecfeff" },
  { brand: "#111827", background: "#ffffff" },
];
const DESIGN_DEFAULTS = {
  theme: "classic", brand_color: "#2563eb", background_color: "#f4f5f7", surface_color: "#ffffff",
  text_color: "#1f2933", muted_color: "#6b7280", font: "system", font_size: 16, logo_url: "", logo_width: 140,
  header_image_url: "", button_style: "rounded", button_align: "left", content_width: 600, corner_radius: 10,
  show_signature: true,
};

function saveTemplate() {
  setText("#template-status", store("polymail:template", state.template) ? "Saved in this browser" : "Too large to save in this browser");
}

let parseSeq = 0;
async function parseYaml(initial) {
  const seq = ++parseSeq;
  try {
    const r = await api("/api/template/parse", { method: "POST", json: { yaml: state.template.yaml } });
    if (seq !== parseSeq) return;
    state.model = r.model;
    if (!state.model.translations[state.lang]) state.lang = state.model.default_language;
    renderStudio();
    if (!initial) { refreshPreview(); checkTemplate(true); }
  } catch (err) {
    if (seq !== parseSeq) return;
    showProblems([{ text: err.message, kind: "bad" }]);
    if (initial && !state.model) {  // broken saved template: fall back to the built-in one
      state.template = await api("/api/template/default");
      await parseYaml(true);
    }
  }
}
const parseSoon = debounce(() => parseYaml(false), 600);

let buildSeq = 0;
const buildSoon = debounce(async () => {
  const seq = ++buildSeq;
  try {
    const r = await api("/api/template/build", { method: "POST", json: { model: state.model } });
    if (seq !== buildSeq) return;
    state.template.yaml = r.yaml;
    saveTemplate();
    if (state.activeFile === "yaml" && document.activeElement !== $("#editor")) $("#editor").value = r.yaml;
    refreshPreview();
    checkTemplate(true);
  } catch (err) {
    showProblems([{ text: err.message, kind: "bad" }]);
  }
}, 350);
function modelChanged() { setText("#template-status", "Saving…"); buildSoon(); refreshOverview(); }

function renderStudio() {
  const m = state.model;
  if (!m) return;
  if (document.activeElement !== $("#tpl-name")) $("#tpl-name").value = m.name || "";
  renderLangTabs();
  renderFields();
  renderDefaults();
  renderDesign();
  renderVarChips();
  fillSelect($("#preview-lang"), Object.keys(m.translations), "Language as chosen", (l) => `${l} · ${langName(l)}`);
  if (document.activeElement !== $("#editor")) $("#editor").value = state.template[state.activeFile] || "";
}

$("#tpl-name").addEventListener("input", () => { state.model.name = $("#tpl-name").value; modelChanged(); });

// studio tabs
$$("#studio-tabs button").forEach((b) => b.addEventListener("click", () => {
  $$("#studio-tabs button").forEach((x) => x.classList.toggle("active", x === b));
  $$(".tab-panel").forEach((p) => { p.hidden = p.dataset.panel !== b.dataset.tab; });
  if (b.dataset.tab === "code") showFile(state.activeFile);
}));

// ---- languages
function missingKeys(lang) {
  const m = state.model;
  const base = Object.keys(m.translations[m.default_language] || {});
  const strings = m.translations[lang] || {};
  return base.filter((k) => !(k in strings));
}
function renderLangTabs() {
  const m = state.model;
  const tabs = $("#lang-tabs");
  tabs.replaceChildren();
  const langs = Object.keys(m.translations);
  langs.forEach((lang) => {
    const b = el("button", null, "lang-tab" + (lang === state.lang ? " active" : ""));
    b.type = "button"; b.setAttribute("role", "tab"); b.title = langName(lang);
    const missing = missingKeys(lang).length;
    const dot = el("span", null, "dot" + (missing ? " partial" : ""));
    dot.title = missing ? `${missing} texts use the default language` : "Complete";
    b.append(dot, document.createTextNode(lang));
    if (lang === m.default_language) b.append(el("small", "default"));
    b.addEventListener("click", () => { state.lang = lang; renderLangTabs(); renderFields(); $("#preview-lang").value = lang; refreshPreview(); });
    tabs.append(b);
  });
  const add = $("#add-lang");
  add.replaceChildren(el("option", "+ Add language"));
  add.firstChild.value = "";
  ADD_LANGS.filter((l) => !langs.includes(l)).forEach((l) => { const o = el("option", `${langName(l)} (${l})`); o.value = l; add.append(o); });
  const o = el("option", "Other code…"); o.value = "*"; add.append(o);
  $("#is-default").checked = state.lang === m.default_language;
  $("#is-default").disabled = state.lang === m.default_language;
  $("#remove-lang").disabled = state.lang === m.default_language || langs.length < 2;
  $("#copy-default").disabled = state.lang === m.default_language;
  const missing = missingKeys(state.lang).length;
  setText("#lang-info", state.lang === m.default_language
    ? `${langName(state.lang)}: other languages fall back to this text.`
    : `${langName(state.lang)}${missing ? ` · ${missing} empty, using ${m.default_language} text` : " · complete"}`);
}

$("#add-lang").addEventListener("change", () => {
  let code = $("#add-lang").value;
  if (code === "*") code = (prompt("Language code (BCP 47), for example it, pt-BR or zh-Hant:") || "").trim();
  $("#add-lang").value = "";
  if (!code) return;
  if (!/^[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8})*$/.test(code)) { toast(`“${code}” is not a language code`, "bad"); return; }
  if (state.model.translations[code]) { state.lang = code; renderStudio(); return; }
  state.model.translations[code] = {};
  state.lang = code;
  renderStudio();
  $("#preview-lang").value = code;
  modelChanged();
  toast(`${langName(code)} added. Empty texts use the ${state.model.default_language} version until you translate them.`);
});
$("#is-default").addEventListener("change", () => {
  if (!$("#is-default").checked) return;
  state.model.default_language = state.lang;
  renderStudio(); modelChanged();
});
$("#remove-lang").addEventListener("click", () => {
  if (!confirm(`Remove ${langName(state.lang)} (${state.lang}) and its texts? Contacts in this language get the ${state.model.default_language} email.`)) return;
  delete state.model.translations[state.lang];
  state.lang = state.model.default_language;
  renderStudio(); modelChanged();
});
$("#copy-default").addEventListener("click", () => {
  const m = state.model;
  const base = m.translations[m.default_language];
  const strings = m.translations[state.lang];
  const missing = missingKeys(state.lang);
  missing.forEach((k) => { strings[k] = base[k]; });
  renderStudio(); modelChanged();
  toast(missing.length ? `${plural(missing.length, "text")} copied from ${m.default_language}: translate them now` : "Nothing was missing");
});

// ---- fields
function allKeys() {
  const keys = new Set();
  Object.values(state.model.translations).forEach((s) => Object.keys(s).forEach((k) => keys.add(k)));
  return [...FIELDS.map((f) => f.key), ...[...keys].filter((k) => !KNOWN.has(k)).sort()];
}

function renderFields() {
  const m = state.model;
  const box = $("#content-fields");
  box.replaceChildren();
  const isDefault = state.lang === m.default_language;
  const strings = m.translations[state.lang];
  const base = m.translations[m.default_language] || {};
  allKeys().forEach((key) => {
    const meta = FIELDS.find((f) => f.key === key) || { key, label: key, custom: true, area: String(base[key] || strings[key] || "").includes("\n") };
    const wrap = el("div", null, "cfield");
    const head = el("div", null, "cfield-head");
    const id = `f-${key}`;
    const label = el("label", meta.label); label.htmlFor = id;
    const left = el("div"); left.append(label);
    if (meta.hint) { left.append(document.createTextNode(" ")); left.append(el("span", meta.hint, "hint")); }
    head.append(left);
    const right = el("div");
    let counter = null;
    if (meta.max) { counter = el("span", "", "count"); right.append(counter); }
    if (meta.custom) {
      const rm = el("button", "Remove", "rm"); rm.type = "button";
      rm.addEventListener("click", () => {
        if (!confirm(`Remove “${key}” from every language?`)) return;
        Object.values(m.translations).forEach((s) => delete s[key]);
        renderFields(); modelChanged();
      });
      right.append(rm);
    }
    head.append(right);
    wrap.append(head);
    if (meta.area) wrap.append(bodyToolbar(id));
    const input = meta.area ? el("textarea") : el("input");
    if (!meta.area) input.type = "text";
    input.id = id; input.spellcheck = true; input.lang = state.lang;
    input.dir = /^(ar|he|fa|ur|ps|yi|dv|ckb|ug)(-|$)/i.test(state.lang) ? "rtl" : "auto";
    input.value = key in strings ? strings[key] : "";
    if (!isDefault && !(key in strings) && base[key]) input.placeholder = `${m.default_language}: ${base[key].replace(/\s+/g, " ").slice(0, 120)}`;
    else if (isDefault && !input.value) input.placeholder = meta.custom ? "" : "empty";
    const note = el("div", "", "warns");
    const update = () => {
      if (counter) {
        const length = input.value.replace(/\{\{.*?\}\}/g, "xxxxxxxx").length;
        counter.textContent = `${length}/${meta.max}`;
        counter.classList.toggle("over", length > meta.max);
      }
      const words = SPAM_WORDS.filter((w) => (key === "subject" || key === "body" || key === "preheader")
        && new RegExp(`(^|[^a-z])${w.replace(/[$%]/g, "\\$&")}([^a-z]|$)`, "i").test(input.value));
      const shouting = key === "subject" && /[A-Z]{6,}/.test(input.value.replace(/\{\{.*?\}\}/g, ""));
      const marks = key === "subject" && /!{2,}/.test(input.value);
      const tips = [];
      if (words.length) tips.push(`Words that spam filters dislike: ${words.join(", ")}`);
      if (shouting) tips.push("Avoid ALL CAPS in the subject");
      if (marks) tips.push("Avoid several exclamation marks");
      note.textContent = tips.join(" · ");
    };
    input.addEventListener("focus", () => { state.lastField = input; });
    input.addEventListener("input", () => {
      const value = input.value;
      if (value === "" && !isDefault) delete strings[key];
      else if (value === "" && isDefault && !Object.entries(m.translations).some(([l, s]) => l !== state.lang && key in s)) delete strings[key];
      else strings[key] = value;
      update();
      modelChanged();
      renderLangTabsSoon();
    });
    update();
    wrap.append(input, note);
    box.append(wrap);
  });
}
const renderLangTabsSoon = debounce(renderLangTabs, 400);

function bodyToolbar(targetId) {
  const bar = el("div", null, "toolbar");
  const target = () => document.getElementById(targetId);
  const wrapWith = (before, after, fallback) => {
    const t = target();
    const s = t.selectionStart, e = t.selectionEnd;
    const selected = t.value.slice(s, e) || fallback;
    t.setRangeText(before + selected + after, s, e, "select");
    t.dispatchEvent(new Event("input"));
    t.focus();
  };
  const tools = [
    ["B", "b", "Bold", () => wrapWith("<strong>", "</strong>", "bold text")],
    ["I", "i", "Italic", () => wrapWith("<em>", "</em>", "italic text")],
    ["Link", "", "Insert a link", () => {
      const url = (prompt("Link address (https://…):", "https://") || "").trim();
      if (!/^(https?:\/\/|mailto:|\{\{)/.test(url)) return;
      wrapWith(`<a href="${url.replace(/"/g, "&quot;")}">`, "</a>", "link text");
    }],
    ["• List", "", "Bulleted list", () => wrapWith("<ul><li>", "</li><li>Second point</li></ul>", "First point")],
    ["If/else", "", "Text that depends on a column", () => wrapWith("{% if company %}", "{% else %}your team{% endif %}", "{{ company }}")],
  ];
  tools.forEach(([text, cls, title, fn]) => {
    const b = el("button", text, cls); b.type = "button"; b.title = title;
    b.addEventListener("mousedown", (e) => e.preventDefault());
    b.addEventListener("click", fn);
    bar.append(b);
  });
  return bar;
}

$("#add-key").addEventListener("click", () => {
  const key = $("#new-key").value.trim();
  if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(key)) { toast("Use letters, digits and _ only, for example offer_line", "bad"); return; }
  if (allKeys().includes(key)) { toast(`“${key}” already exists`, "warn"); return; }
  state.model.translations[state.model.default_language][key] = "";
  $("#new-key").value = "";
  renderFields(); modelChanged();
  toast(`Added “${key}”. Use it in the layout as {{ t.${key} }} (Code tab).`);
});

// ---- variables palette
function renderVarChips() {
  const box = $("#var-chips");
  box.replaceChildren();
  const groups = [
    ["first_name", "last_name", "full_name", "company", "title", "country", "email"],
    ["from_name", "sender_company", "sender_title", "sender_phone"],
    state.model ? Object.keys(state.model.defaults || {}) : [],
    state.columns,
  ];
  const seen = new Set();
  groups.forEach((names, i) => names.forEach((name) => {
    if (seen.has(name)) return;
    seen.add(name);
    const chip = el("button", `{{ ${name} }}`, "chip" + (i % 2 ? " alt" : ""));
    chip.type = "button";
    chip.title = ["Contact column", "Sender setting", "Placeholder value", "Column of your file"][i];
    chip.addEventListener("mousedown", (e) => e.preventDefault());
    chip.addEventListener("click", () => insertVariable(name));
    box.append(chip);
  }));
}
function insertVariable(name) {
  const t = state.lastField && document.body.contains(state.lastField) ? state.lastField : $("#f-body");
  if (!t) return;
  const text = `{{ ${name} }}`;
  const s = t.selectionStart ?? t.value.length, e = t.selectionEnd ?? t.value.length;
  t.setRangeText(text, s, e, "end");
  t.dispatchEvent(new Event("input"));
  t.focus();
}

// ---- defaults (placeholder values)
function renderDefaults() {
  const rows = $("#defaults-rows");
  rows.replaceChildren();
  Object.entries(state.model.defaults || {}).forEach(([k, v]) => rows.append(defaultRow(k, v)));
}
function defaultRow(key, value) {
  const row = el("div", null, "kv");
  const k = el("input"); k.type = "text"; k.value = key; k.placeholder = "name"; k.spellcheck = false; k.setAttribute("aria-label", "Name");
  const v = el("input"); v.type = "text"; v.value = value === null || value === undefined ? "" : String(value);
  v.placeholder = key === "cta_url" ? "https://…" : "value"; v.setAttribute("aria-label", "Value");
  if (key === "cta_url") v.title = "The button's link";
  const rm = el("button"); rm.type = "button"; rm.title = "Remove"; rm.append(icon("x"));
  rm.addEventListener("click", () => { row.remove(); collectDefaults(); });
  [k, v].forEach((i) => i.addEventListener("input", collectDefaults));
  row.append(k, v, rm);
  return row;
}
function collectDefaults() {
  const out = {};
  $$("#defaults-rows .kv").forEach((row) => {
    const [k, v] = $$("input", row);
    const key = k.value.trim();
    k.style.borderColor = key && !/^[A-Za-z_][A-Za-z0-9_]*$/.test(key) ? "var(--bad)" : "";
    if (/^[A-Za-z_][A-Za-z0-9_]*$/.test(key)) out[key] = /^\d+$/.test(v.value) && v.value.length < 10 ? Number(v.value) : v.value;
  });
  state.model.defaults = out;
  modelChanged();
  renderVarChipsSoon();
}
const renderVarChipsSoon = debounce(renderVarChips, 500);
$("#add-default").addEventListener("click", () => {
  const row = defaultRow("", "");
  $("#defaults-rows").append(row);
  $("input", row).focus();
});

// ---- design
function mini(theme, brand, background) {
  const m = el("div", null, "mini " + theme);
  m.style.setProperty("--mini-brand", brand);
  m.style.setProperty("--mini-bg", theme === "minimal" ? "#ffffff" : background);
  const c = el("div", null, "card");
  if (theme === "banner") c.append(el("div", null, "bar"));
  if (theme === "card") c.append(el("div", null, "img"));
  if (theme === "classic") { const logo = el("i"); logo.style.width = "30%"; logo.style.background = brand; m.append(logo); }
  [80, 95, 60].forEach((w) => { const line = el("i"); line.style.width = `${w}%`; c.append(line); });
  c.append(el("div", null, "btnm"));
  m.append(c);
  return m;
}
function renderThemes() {
  const box = $("#themes");
  box.replaceChildren();
  const d = state.model.design;
  THEMES.forEach((t) => {
    const b = el("button", null, "theme-card" + (d.theme === t.id ? " active" : ""));
    b.type = "button";
    b.append(mini(t.id, d.brand_color, d.background_color), document.createTextNode(t.label));
    b.addEventListener("click", () => setDesign("theme", t.id));
    box.append(b);
  });
}
function renderDesign() {
  const d = state.model.design;
  renderThemes();
  $$("[data-design]").forEach((input) => {
    const key = input.dataset.design;
    if (document.activeElement === input) return;
    if (input.type === "checkbox") input.checked = !!d[key];
    else input.value = d[key] ?? "";
    const code = input.closest(".color") && $("code", input.closest(".color"));
    if (code) code.textContent = d[key];
  });
  $$("[data-out]").forEach((o) => { o.textContent = `${d[o.dataset.out]}px`; });
  $$("[data-seg]").forEach((seg) => $$("button", seg).forEach((b) => b.classList.toggle("active", d[seg.dataset.seg] === b.dataset.value)));
  const swatches = $("#palette-presets");
  if (!swatches.childElementCount) {
    PALETTES.forEach((p) => {
      const s = el("button", null, "swatch"); s.type = "button"; s.title = `${p.brand} on ${p.background}`;
      s.style.background = `linear-gradient(135deg, ${p.brand} 50%, ${p.background} 50%)`;
      s.addEventListener("click", () => { state.model.design.brand_color = p.brand; state.model.design.background_color = p.background; renderDesign(); modelChanged(); });
      swatches.append(s);
    });
  }
}
function setDesign(key, value) {
  state.model.design[key] = value;
  renderDesign();
  modelChanged();
}
$$("[data-design]").forEach((input) => {
  const key = input.dataset.design;
  const handler = () => {
    let value = input.type === "checkbox" ? input.checked : input.value;
    if (input.type === "range") value = Number(value);
    if (input.type === "url") {
      value = value.trim();
      const ok = !value || /^https:\/\/[^\s"'<>()\\]+$/.test(value);
      input.style.borderColor = ok ? "" : "var(--bad)";
      input.title = ok ? "" : "Use a full https:// address";
      if (!ok) return;
    }
    state.model.design[key] = value;
    const code = input.closest(".color") && $("code", input.closest(".color"));
    if (code) code.textContent = value;
    const out = $(`[data-out="${key}"]`);
    if (out) out.textContent = `${value}px`;
    if (key === "brand_color" || key === "background_color") renderThemes();
    modelChanged();
  };
  input.addEventListener(input.type === "checkbox" || input.tagName === "SELECT" ? "change" : "input", handler);
});
$$("[data-seg]").forEach((seg) => $$("button", seg).forEach((b) => b.addEventListener("click", () => setDesign(seg.dataset.seg, b.dataset.value))));
$("#reset-design").addEventListener("click", () => { state.model.design = { ...DESIGN_DEFAULTS }; renderDesign(); modelChanged(); });
$("#use-studio-layout").addEventListener("click", async () => {
  if (!confirm("Replace this template's HTML and text layouts with the studio layout? Your texts are kept.")) return;
  const d = await api("/api/template/default");
  state.template.html = d.html; state.template.text = d.text;
  saveTemplate(); renderStudio(); refreshPreview(); checkTemplate(true);
  toast("Switched to the studio layout");
});

// ---- code editor
function showFile(name) {
  state.activeFile = name;
  $$("#file-tabs button").forEach((t) => t.classList.toggle("active", t.dataset.file === name));
  $("#editor").value = state.template[name] || "";
}
$$("#file-tabs button").forEach((tab) => tab.addEventListener("click", () => showFile(tab.dataset.file)));
const previewSoon = debounce(() => { refreshPreview(); checkTemplate(true); }, 700);
$("#editor").addEventListener("input", () => {
  state.template[state.activeFile] = $("#editor").value;
  saveTemplate();
  if (state.activeFile === "yaml") parseSoon();
  else previewSoon();
});
$("#editor").addEventListener("keydown", (e) => {
  if (e.key === "Tab" && !e.shiftKey && !e.ctrlKey && !e.metaKey) {
    e.preventDefault();
    e.target.setRangeText("  ", e.target.selectionStart, e.target.selectionEnd, "end");
    e.target.dispatchEvent(new Event("input"));
  }
});
$("#reset-template").addEventListener("click", async () => {
  if (!confirm("Replace your template with the built-in one?")) return;
  await useTemplate(await api("/api/template/default"));
  toast("Built-in template restored");
});

async function useTemplate(files) {
  state.template = { yaml: files.yaml || "", html: files.html || "", text: files.text || "" };
  saveTemplate();
  state.lang = "";
  showFile(state.activeFile);
  await parseYaml(false);
}

function showProblems(items) {
  const list = $("#template-problems");
  list.replaceChildren();
  items.forEach((p) => list.append(el("li", p.text, p.kind)));
}

async function checkTemplate(quiet) {
  try {
    const info = await api("/api/template/check", { method: "POST", json: { template: state.template, options: options() } });
    state.info = info;
    showProblems([...info.problems.map((p) => ({ text: p, kind: "warn" })),
      ...(!info.problems.length && !quiet ? [{ text: "No problems found.", kind: "ok" }] : [])]);
    $("#design-warning").hidden = info.uses_design;
    refreshOverview();
  } catch (err) {
    state.info = null;
    showProblems([{ text: err.message, kind: "bad" }]);
  }
}
$("#check-template").addEventListener("click", () => checkTemplate(false));

// ---- export / import
$("#export-template").addEventListener("click", () => {
  const name = ((state.model && state.model.name) || "template").toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "") || "template";
  download(`${name}.polymail.json`, JSON.stringify({ format: "polymail-template", version: 1, ...state.template }, null, 2), "application/json");
});
$("#import-template").addEventListener("change", async (e) => {
  const file = e.target.files[0];
  e.target.value = "";
  if (!file) return;
  const text = await file.text();
  try {
    if (/\.ya?ml$/i.test(file.name)) {
      await useTemplate({ ...state.template, yaml: text });
    } else {
      const data = JSON.parse(text);
      if (!data || typeof data.yaml !== "string") throw new Error("This file is not a Polymail template export.");
      await useTemplate(data);
    }
    toast(`Loaded ${file.name}`);
  } catch (err) { toast(err.message, "bad"); }
});

// ---- gallery
async function openGallery() {
  const dialog = $("#gallery");
  const grid = $("#gallery-grid");
  if (!grid.childElementCount) {
    grid.append(el("p", "Loading…", "muted"));
    try {
      const r = await api("/api/template/gallery");
      grid.replaceChildren();
      r.templates.forEach((t) => {
        const c = el("article", null, "g-card");
        const thumb = el("div", null, "g-thumb");
        thumb.append(mini(t.theme, t.brand_color, t.background_color));
        const body = el("div", null, "g-body");
        const langs = el("div", null, "g-langs");
        t.languages.forEach((l) => { const s = el("span", l, "lang-tag"); s.title = langName(l); langs.append(s); });
        const use = el("button", "Use this template", "btn btn-primary btn-sm"); use.type = "button";
        use.addEventListener("click", async () => {
          busy(use, true, "Loading…");
          try {
            await useTemplate(await api(`/api/template/starter/${encodeURIComponent(t.id)}`));
            dialog.close();
            toast(`“${t.name}” loaded. Edit the texts and design, then preview.`);
          } catch (err) { toast(err.message, "bad"); } finally { busy(use, false); }
        });
        body.append(el("h3", t.name), el("p", t.description), langs, use);
        c.append(thumb, body);
        grid.append(c);
      });
    } catch (err) { grid.replaceChildren(el("p", err.message, "error")); }
  }
  dialog.showModal();
}
$("#open-gallery").addEventListener("click", openGallery);
$("#gallery").addEventListener("click", (e) => { if (e.target === $("#gallery")) $("#gallery").close(); });

// ------------------------------------------------------------------ preview and test
function previewRequest() {
  const idx = $("#preview-contact").value;
  return {
    template: state.template, options: options(),
    language: $("#preview-lang").value || undefined,
    contact: idx === "" ? undefined : state.contacts[Number(idx)],
    campaign: campaignName() || "preview",
  };
}

let previewSeq = 0;
async function refreshPreview() {
  if ($("#app").hidden || $('[data-view="studio"]').hidden || !state.template.yaml) return;
  const seq = ++previewSeq;
  const button = $("#preview-btn");
  button.classList.add("spin");
  try {
    const p = await api("/api/preview", { method: "POST", json: previewRequest() });
    if (seq !== previewSeq) return;
    setText("#preview-error", "");
    const from = p.headers.From || "";
    const match = from.match(/^(.*?)\s*<(.+)>$/);
    const name = match ? match[1].replace(/^"|"$/g, "") : from;
    setText("#pv-from", name || from);
    setText("#pv-addr", match ? `<${match[2]}>` : "");
    setText("#pv-avatar", (name || "P").trim().charAt(0).toUpperCase());
    setText("#pv-subject", p.subject);
    setText("#pv-pre", p.preheader);
    const pill = $("#pv-lang"); pill.textContent = p.language; pill.title = `${langName(p.language)}: ${p.reason}`;
    $("#pv-placeholder").hidden = !p.placeholder_sender;
    $("#preview-frame").srcdoc = p.html;   // sandboxed: no scripts, no access to this page
    setText("#preview-text", p.text);
    $("#preview-text").dir = p.direction;
  } catch (err) {
    if (seq === previewSeq) setText("#preview-error", err.message);
  } finally { if (seq === previewSeq) button.classList.remove("spin"); }
}
$("#preview-btn").addEventListener("click", refreshPreview);
$("#preview-lang").addEventListener("change", () => {
  const l = $("#preview-lang").value;
  if (l && state.model && state.model.translations[l] && l !== state.lang) { state.lang = l; renderLangTabs(); renderFields(); }
  refreshPreview();
});
$("#preview-contact").addEventListener("change", refreshPreview);
$$("#device button").forEach((b) => b.addEventListener("click", () => {
  $$("#device button").forEach((x) => x.classList.toggle("active", x === b));
  $("#frame-wrap").classList.toggle("mobile", b.dataset.device === "mobile");
}));
$$("#view-mode button").forEach((b) => b.addEventListener("click", () => {
  $$("#view-mode button").forEach((x) => x.classList.toggle("active", x === b));
  $("#preview-frame").hidden = b.dataset.viewMode !== "html";
  $("#preview-text").hidden = b.dataset.viewMode !== "text";
}));

$("#test-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const button = e.submitter || $("#test-form button");
  status("#test-status", "");
  if (!senderReady()) { status("#test-status", "Set up the sender first (Sender page), then send a test.", "warn"); return; }
  busy(button, true, "Sending…");
  try {
    const r = await api("/api/test", { method: "POST", json: { ...previewRequest(), to: $("#test-to").value } });
    status("#test-status", `Sent to ${r.to} in ${r.language}. Check the inbox and the spam folder.`, "ok");
    store("polymail:test-to", $("#test-to").value);
  } catch (err) {
    status("#test-status", err.message, "bad");
  } finally { busy(button, false); }
});
$("#test-to").value = load("polymail:test-to", "");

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
function remainingCount() {
  const sent = sentSet(), blocked = suppressedSet();
  return audienceContacts().filter((c) => !sent.has(lower(c.email)) && !blocked.has(lower(c.email))).length;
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
  if (!state.log.length) {
    const tr = el("tr"); const td = el("td", "Nothing sent in this campaign yet.", "muted"); td.colSpan = 5; tr.append(td); body.append(tr);
  }
}

function updateSendStats() {
  const counts = {};
  state.log.forEach((r) => { counts[r.status] = (counts[r.status] || 0) + 1; });
  const remaining = remainingCount();
  $("#send-stats").replaceChildren(stat("to send", remaining), stat("sent", counts.sent || 0, "good"),
    stat("dry run", counts["dry-run"] || 0), stat("failed", counts.failed || 0, counts.failed ? "bad" : ""),
    stat("bounced", counts.bounced || 0, counts.bounced ? "bad" : ""),
    stat("skipped", (counts["skipped-suppressed"] || 0), ""));
  const total = audienceContacts().length;
  const seg = audienceSegment();
  setText("#audience-line", seg ? `${plural(total, "contact")} of ${state.contacts.length} match “${seg.name}”. Only they are emailed.` : "");
  $("#bar").style.width = total ? `${Math.round(100 * (total - remaining) / total)}%` : "0";
  refreshOverview();
}

$("#download-log").addEventListener("click", () => {
  const quote = (v) => { const s = String(v ?? ""); return /[",\n\r]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s; };
  const csv = [LOG_FIELDS.join(","), ...state.log.map((r) => LOG_FIELDS.map((f) => quote(r[f])).join(","))].join("\r\n");
  download(`${campaignName() || "campaign"}-log.csv`, "\ufeff" + csv, "text/csv;charset=utf-8");
});

function parseCsv(text) {
  const rows = []; let row = [], cell = "", quoted = false;
  for (let i = 0; i < text.length; i++) {
    const ch = text[i];
    if (quoted) {
      if (ch === '"' && text[i + 1] === '"') { cell += '"'; i++; }
      else if (ch === '"') quoted = false;
      else cell += ch;
    } else if (ch === '"') quoted = true;
    else if (ch === ",") { row.push(cell); cell = ""; }
    else if (ch === "\n" || ch === "\r") {
      if (ch === "\r" && text[i + 1] === "\n") i++;
      row.push(cell); rows.push(row); row = []; cell = "";
    } else cell += ch;
  }
  if (cell || row.length) { row.push(cell); rows.push(row); }
  return rows;
}

$("#upload-log").addEventListener("change", async (e) => {
  const file = e.target.files[0];
  if (!file) return;
  const rows = parseCsv((await file.text()).replace(/^\ufeff/, ""));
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
    const add = r.emails.filter((x) => !existing.has(lower(x)));
    if (add.length) $("#suppression").value = ($("#suppression").value.trim() + "\n" + add.join("\n")).trim();
    store("polymail:suppression", $("#suppression").value);
    updateSendStats();
    setText("#send-status", `${add.length} new unsubscribed addresses added (${r.emails.length} in the database).`);
  } catch (err) { setText("#send-error", err.message); }
});

// ------------------------------------------------------------------ deliverability
const DV_KEY = "polymail:deliverability";
const dv = Object.assign({ domain: null, list: null, listFor: 0, content: null }, load(DV_KEY, {}));
const guards = Object.assign({ maxBounce: 5, maxBlocks: 3, warmup: false, warmupStart: "" }, load("polymail:guards", {}));
function saveDv() { store(DV_KEY, { domain: dv.domain, list: dv.list, listFor: dv.listFor, content: dv.content }); }
const today = () => new Date().toISOString().slice(0, 10);
const scoreKind = (n) => (n >= 85 ? "good" : n >= 60 ? "warn" : "bad");

function gauge(sel, value, note) {
  const g = $(sel);
  g.className = "dv-gauge " + (value === null ? "" : scoreKind(value));
  $("b", g).textContent = value === null ? "–" : String(value);
  $("small", g).textContent = note;
}

function renderDeliverability() {
  const d = dv.domain;
  gauge("#dv-g-domain", d ? d.score : null, d ? `${d.domain}${d.provider ? " · " + d.provider : ""}` : "Not checked");
  const list = dv.list;
  if (list) {
    const n = list.length || 1;
    const bad = list.filter((r) => r.verdict === "undeliverable").length;
    const risky = list.filter((r) => r.verdict === "risky").length;
    const stale = dv.listFor !== state.contacts.length ? " · contacts changed, check again" : "";
    gauge("#dv-g-list", Math.round(100 * (n - bad - risky * 0.5) / n), `${bad} undeliverable, ${risky} risky${stale}`);
  } else gauge("#dv-g-list", null, state.contacts.length ? `${plural(state.contacts.length, "contact")} to check` : "Import contacts first");
  const c = dv.content;
  gauge("#dv-g-content", c ? c.score : null, c ? `Lowest of ${plural(c.languages.length, "language")}` : "Not checked");
  const scores = [d && d.score, list && Number($("#dv-g-list b").textContent), c && c.score].filter((x) => typeof x === "number");
  badge("#nav-deliverability", scores.length ? String(Math.min(...scores)) : "", scores.length ? (Math.min(...scores) >= 85 ? "ok" : "todo") : "");
  renderDomain(); renderList(); renderContent(); renderGuards();
}

function copyButton(text) {
  const b = el("button", "Copy", "btn btn-xs");
  b.type = "button";
  b.addEventListener("click", async () => {
    try { await navigator.clipboard.writeText(text); toast("Copied"); } catch { toast("Copy failed: select the text instead.", "bad"); }
  });
  return b;
}

function renderDomain() {
  const list = $("#dv-domain-checks");
  list.replaceChildren();
  const d = dv.domain;
  $("#dv-reqs-box").hidden = !d;
  if (!d) return;
  d.checks.forEach((c) => {
    const li = el("li", null, "dv-check");
    const head = el("div", null, "dv-check-head");
    head.append(el("span", c.status, "dv-pill " + c.status), el("h4", c.label));
    li.append(head, el("p", c.summary));
    if (c.record) {
      const rec = el("div", null, "dv-record");
      rec.append(el("code", c.record), copyButton(c.record));
      li.append(rec);
    }
    (c.details || []).forEach((t) => li.append(el("p", t, "muted")));
    if (c.fix) li.append(el("p", `Fix: ${c.fix}`, "dv-fix"));
    list.append(li);
  });
  const reqs = $("#dv-reqs");
  reqs.replaceChildren();
  d.requirements.forEach((r) => {
    const li = el("li", null, r.met === true ? "met" : r.met === false ? "unmet" : "");
    li.append(el("span", r.met === true ? "✓" : r.met === false ? "✕" : "?", "dv-mark"));
    const body = el("div", r.label);
    if (r.hint) body.append(el("small", r.hint));
    li.append(body);
    reqs.append(li);
  });
}

async function checkDomain() {
  const button = $("#dv-check-domain");
  busy(button, true, "Checking DNS…");
  $("#dv-domain-status").hidden = true;
  try {
    dv.domain = await api("/api/deliverability/domain", { method: "POST", json: {
      from_email: state.config.sender ? state.config.sender.from_email : "", dkim_selector: $("#dv-selector").value.trim() } });
    store("polymail:dkim-selector", $("#dv-selector").value.trim());
    saveDv(); renderDeliverability();
  } catch (err) {
    $("#dv-domain-status").hidden = false; status("#dv-domain-status", err.message, "bad");
  } finally { busy(button, false); }
}

function renderList() {
  const list = dv.list;
  $("#dv-list-box").hidden = !list;
  $("#dv-list-stats").replaceChildren();
  if (!list) return;
  const count = (v) => list.filter((r) => r.verdict === v).length;
  $("#dv-list-stats").replaceChildren(stat("look fine", count("ok"), "good"), stat("risky", count("risky"), count("risky") ? "warn" : ""),
    stat("undeliverable", count("undeliverable"), count("undeliverable") ? "bad" : ""), stat("could not verify", count("unknown")));
  const showRisky = $("#dv-show-risky").checked;
  const rows = list.filter((r) => r.verdict === "undeliverable" || (showRisky && r.verdict === "risky"));
  const body = $("#dv-list-table tbody");
  body.replaceChildren();
  rows.slice(0, 500).forEach((r) => {
    const tr = el("tr");
    tr.append(el("td", r.email));
    const v = el("td"); v.append(el("span", r.verdict, "dv-pill " + r.verdict)); tr.append(v);
    tr.append(el("td", r.reasons.join(" ")), el("td", r.suggestion));
    body.append(tr);
  });
  if (!rows.length) {
    const tr = el("tr"); const td = el("td", "No problem addresses found.", "muted"); td.colSpan = 4; tr.append(td); body.append(tr);
  }
  $("#dv-fix-typos").hidden = !list.some((r) => r.suggestion);
}
$("#dv-show-risky").addEventListener("change", renderList);

async function checkList() {
  if (!state.contacts.length) { $("#dv-list-status").hidden = false; status("#dv-list-status", "Import contacts first (Contacts page).", "warn"); return; }
  const button = $("#dv-check-list");
  busy(button, true, "Checking…");
  $("#dv-list-status").hidden = false;
  const emails = [...new Set(state.contacts.map((c) => lower(c.email)))];
  const results = [];
  try {
    for (let i = 0; i < emails.length; i += 500) {
      status("#dv-list-status", `Checked ${i} of ${emails.length} addresses…`);
      const r = await api("/api/deliverability/addresses", { method: "POST", json: { emails: emails.slice(i, i + 500) } });
      results.push(...r.results);
    }
    dv.list = results; dv.listFor = state.contacts.length;
    saveDv(); renderDeliverability();
    $("#dv-list-status").hidden = true;
  } catch (err) { status("#dv-list-status", err.message, "bad"); }
  finally { busy(button, false); }
}

function addToSuppression(emails) {
  const existing = suppressedSet();
  const add = emails.filter((x) => !existing.has(lower(x)));
  if (add.length) $("#suppression").value = ($("#suppression").value.trim() + "\n" + add.join("\n")).trim();
  store("polymail:suppression", $("#suppression").value);
  updateSendStats();
  return add.length;
}

$("#dv-suppress-bad").addEventListener("click", () => {
  const n = addToSuppression((dv.list || []).filter((r) => r.verdict === "undeliverable").map((r) => r.email));
  toast(n ? `${plural(n, "address", "addresses")} added to Do not email` : "They are all on the list already");
});

$("#dv-fix-typos").addEventListener("click", () => {
  const fixes = new Map((dv.list || []).filter((r) => r.suggestion).map((r) => [lower(r.email), r.suggestion]));
  if (!fixes.size || !confirm(`Correct ${plural(fixes.size, "address", "addresses")} to the suggested domain? Check a few first: the suggestion is a guess.`)) return;
  let n = 0;
  state.contacts.forEach((c) => { const s = fixes.get(lower(c.email)); if (s) { c.email = s; n++; } });
  dv.list = dv.list.map((r) => (r.suggestion ? { ...r, email: r.suggestion, verdict: "ok", reasons: ["Corrected from a typo."], suggestion: "" } : r));
  saveDv(); renderContacts(); renderDeliverability(); updateSendStats();
  toast(`${plural(n, "contact")} corrected`);
});

function renderContent() {
  const box = $("#dv-content");
  box.replaceChildren();
  const c = dv.content;
  if (!c) return;
  c.languages.forEach((l) => {
    const card = el("div", null, "dv-lang");
    const head = el("div", null, "dv-lang-head");
    const name = el("div"); name.append(el("span", l.language, "lang-tag"), el("span", " " + langName(l.language), "muted small"));
    const score = el("b", l.score); score.style.color = `var(--${scoreKind(l.score)})`;
    head.append(name, score);
    card.append(head);
    if (l.subject) card.append(el("p", l.subject, "small dv-subject"));
    const ul = el("ul");
    if (!l.issues.length) ul.append(el("li", "No issues found.", "muted"));
    l.issues.forEach((i) => { const li = el("li"); li.append(el("span", i.level, "dv-pill " + (i.level === "info" ? "" : i.level)), el("span", i.message)); ul.append(li); });
    card.append(ul);
    box.append(card);
  });
}

// ------------------------------------------------------------------ segments
const SEG_KEY = "polymail:segments";
const BUILTIN_FIELDS = [
  ["Contact", [["country", "Country"], ["title", "Job title"], ["company", "Company"], ["send_language", "Sends in (language)"],
    ["language", "Given language"], ["email_domain", "Email domain"], ["source", "Source file"]]],
  ["Send history", [["emails_sent", "Emails sent", "number"], ["last_emailed", "Last emailed", "date"],
    ["campaigns", "Campaigns received"], ["failed_sends", "Failed sends", "number"], ["unsubscribed", "On do-not-email list", "bool"]]],
];
const BUILTIN = new Map(BUILTIN_FIELDS.flatMap(([, f]) => f.map(([name, label, type]) => [name, { label, type: type || "text" }])));
const PERSONAL = new Set(["email", "first_name", "last_name", "full_name"]);

state.segments = load(SEG_KEY, []);
state.seg = null;            // the segment open in the editor
state.suggestions = [];

function blankSegment() { return { id: "", name: "", description: "", match: "all", rules: [{ field: "country", op: "is", value: "" }] }; }

// Send history from every campaign log kept in this browser.
function engagement() {
  const rows = [];
  try {
    for (let i = 0; i < localStorage.length; i++) {
      const key = localStorage.key(i);
      if (key && key.startsWith("polymail:log:")) rows.push(...load(key, []));
    }
  } catch { /* storage unavailable */ }
  return Segments.engagementFromLogs(rows);
}

function contactRecords() {
  const eng = engagement(), blocked = suppressedSet();
  return state.contacts.map((c) => ({ contact: c, record: Segments.contactRecord(c, eng.get(lower(c.email)), blocked.has(lower(c.email))) }));
}

// Every field a rule can use, with its type and (non-personal) common values.
function fieldCatalog(records) {
  const extra = new Set();
  state.contacts.forEach((c) => Object.keys(c.extra || {}).forEach((k) => { if (!BUILTIN.has(k) && !PERSONAL.has(k)) extra.add(k); }));
  const names = [...BUILTIN.keys(), ...[...extra].sort((a, b) => a.localeCompare(b))];
  return names.map((name) => {
    const values = records.map((r) => r.record[name] ?? "");
    const type = BUILTIN.has(name) ? BUILTIN.get(name).type : Segments.inferType(values);
    const counts = new Map();
    values.forEach((v) => { const s = String(v).trim(); if (s) counts.set(s, (counts.get(s) || 0) + 1); });
    const entry = { name, label: BUILTIN.has(name) ? BUILTIN.get(name).label : name, type, group: BUILTIN.has(name) ? "" : "Your columns",
      filled: values.filter((v) => String(v).trim()).length, distinct: counts.size };
    if (type === "text" || type === "bool") {
      entry.top = [...counts].sort((a, b) => b[1] - a[1]).slice(0, 12).map(([value, count]) => ({ value, count }));
    } else if (type === "number" || type === "date") {
      const sorted = [...counts.keys()].sort(type === "number" ? (a, b) => Segments.asNumber(a) - Segments.asNumber(b) : undefined);
      if (sorted.length) { entry.min = sorted[0]; entry.max = sorted[sorted.length - 1]; }
    }
    return entry;
  });
}

function matching(segment, records) {
  return records.filter((r) => Segments.segmentMatches(segment, r.record));
}

function opValueLabel(rule, fields) {
  const f = fields.find((x) => x.name === rule.field);
  const label = f ? f.label : rule.field;
  const op = Segments.OP_LABELS[rule.op] || rule.op;
  const value = Array.isArray(rule.value) ? rule.value.join(", ") : rule.value;
  if (rule.op.includes("within_last_days")) return `${label} ${op.replace("…", value)}`;
  return Segments.OPERATORS[rule.op] === "none" ? `${label} ${op}` : `${label} ${op} ${value}`;
}

function describeSegment(segment, fields) {
  const rules = segment.rules.filter(Segments.isComplete);
  if (!rules.length) return "Everyone";
  return rules.map((r) => opValueLabel(r, fields)).join(segment.match === "any" ? " or " : " and ");
}

function renderSegments() {
  const has = state.contacts.length > 0;
  $("#seg-empty").hidden = has;
  if (!state.seg) state.seg = state.segments[0] ? structuredClone(state.segments[0]) : blankSegment();
  const records = contactRecords();
  const fields = fieldCatalog(records);
  renderSegList(records, fields);
  renderEditor(fields);
  renderMatches(records);
  const aiOff = !(state.config && state.config.ai && state.config.ai.available);
  $("#ai-build").disabled = aiOff; $("#ai-suggest").disabled = aiOff;
  if (aiOff) setText("#ai-error", "AI segmentation needs an AI gateway: add AI_GATEWAY_API_KEY, deploy on Vercel, or connect Neon AI Gateway. The rule builder below works without it.");
}

function renderSegList(records, fields) {
  const list = $("#seg-list");
  list.replaceChildren();
  if (!state.segments.length) { list.append(el("li", "No saved segments yet.", "muted small")); }
  state.segments.forEach((s) => {
    const li = el("li");
    const b = el("button", null, "seg-item" + (state.seg && state.seg.id === s.id ? " active" : ""));
    b.type = "button";
    const head = el("span", null, "seg-item-head");
    head.append(el("b", s.name || "Untitled"), el("span", String(matching(s, records).length), "count-pill"));
    b.append(head, el("span", describeSegment(s, fields), "muted tiny"));
    b.addEventListener("click", () => { state.seg = structuredClone(s); setText("#seg-status", ""); renderSegments(); });
    li.append(b); list.append(li);
  });
  badge("#nav-segments", state.segments.length ? String(state.segments.length) : "");
}

function fieldSelect(rule, fields) {
  const select = el("select"); select.setAttribute("aria-label", "Field");
  const groups = [...BUILTIN_FIELDS.map(([g, f]) => [g, f.map(([n]) => n)]),
    ["Your columns", fields.filter((f) => f.group).map((f) => f.name)]];
  if (rule.field && !fields.some((f) => f.name === rule.field)) groups.push(["Not in this list", [rule.field]]);
  groups.forEach(([g, names]) => {
    if (!names.length) return;
    const og = document.createElement("optgroup"); og.label = g;
    names.forEach((n) => {
      const f = fields.find((x) => x.name === n);
      const o = el("option", f ? f.label : n); o.value = n; og.append(o);
    });
    select.append(og);
  });
  select.value = rule.field;
  return select;
}

function renderEditor(fields) {
  const s = state.seg;
  if (document.activeElement !== $("#seg-name")) $("#seg-name").value = s.name;
  if (document.activeElement !== $("#seg-desc")) $("#seg-desc").value = s.description || "";
  $("#seg-match").value = s.match;
  $("#seg-delete").hidden = !s.id;
  const box = $("#seg-rules");
  box.replaceChildren();
  s.rules.forEach((rule, i) => {
    const f = fields.find((x) => x.name === rule.field) || { type: "text", top: [] };
    const row = el("div", null, "rule-row");
    const fsel = fieldSelect(rule, fields);
    fsel.addEventListener("change", () => {
      const nf = fields.find((x) => x.name === fsel.value) || { type: "text" };
      const ops = Segments.OPS_BY_TYPE[nf.type];
      s.rules[i] = { field: fsel.value, op: ops.includes(rule.op) ? rule.op : ops[0], value: "" };
      segChanged(true);
    });
    const osel = el("select"); osel.setAttribute("aria-label", "Condition");
    const ops = [...Segments.OPS_BY_TYPE[f.type]];
    if (!ops.includes(rule.op)) ops.push(rule.op);
    ops.forEach((op) => { const o = el("option", Segments.OP_LABELS[op]); o.value = op; osel.append(o); });
    osel.value = rule.op;
    osel.addEventListener("change", () => {
      const wasList = Segments.OPERATORS[rule.op] === "list", isList = Segments.OPERATORS[osel.value] === "list";
      rule.op = osel.value;
      if (wasList !== isList) rule.value = isList ? (rule.value ? [String(rule.value)] : []) : (Array.isArray(rule.value) ? rule.value[0] || "" : rule.value);
      segChanged(true);
    });
    row.append(fsel, osel);
    const kind = Segments.OPERATORS[rule.op];
    if (kind !== "none") {
      const input = el("input"); input.setAttribute("aria-label", "Value");
      input.type = kind === "date" ? "date" : "text";
      if (kind === "days" || kind === "number") input.inputMode = "decimal";
      input.placeholder = kind === "list" ? "values, separated by commas" : kind === "days" ? "days" : kind === "number" ? "number" : "value";
      input.value = Array.isArray(rule.value) ? rule.value.join(", ") : (rule.value ?? "");
      if ((kind === "text" || kind === "list") && f.top && f.top.length) {
        const dl = el("datalist"); dl.id = `seg-dl-${i}`;
        f.top.forEach((t) => { const o = el("option"); o.value = t.value; dl.append(o); });
        input.setAttribute("list", dl.id); row.append(dl);
      }
      input.addEventListener("input", () => {
        rule.value = kind === "list" ? input.value.split(",").map((v) => v.trim()).filter(Boolean) : input.value;
        segChanged(false);
      });
      if (kind === "days") { const wrap = el("span", null, "rule-days"); wrap.append(input, el("span", "days", "muted small")); row.append(wrap); }
      else row.append(input);
    } else row.append(el("span", null, "rule-spacer"));
    const del = el("button", null, "icon-btn"); del.type = "button"; del.setAttribute("aria-label", "Remove rule"); del.append(icon("x"));
    del.addEventListener("click", () => { s.rules.splice(i, 1); segChanged(true); });
    row.append(del);
    box.append(row);
  });
  if (!s.rules.length) box.append(el("p", "No rules: the segment contains every contact.", "muted small"));
  $("#seg-add-rule").disabled = s.rules.length >= 20;
}

function renderMatches(records) {
  const rows = matching(state.seg, records);
  setText("#seg-count", String(rows.length));
  setText("#seg-count-of", records.length ? `of ${plural(records.length, "contact")} · ${Math.round(100 * rows.length / records.length)}%` : "contacts");
  const body = $("#seg-table tbody");
  body.replaceChildren();
  rows.slice(0, 100).forEach(({ contact: c, record }) => {
    const tr = el("tr");
    [c.email, record.full_name, c.company, c.country].forEach((v) => tr.append(el("td", v)));
    const td = el("td"); td.append(el("span", c.chosen, "lang-tag")); tr.append(td);
    tr.append(el("td", record.emails_sent === "0" ? "never" : `${record.emails_sent} · last ${record.last_emailed}`));
    body.append(tr);
  });
  setText("#seg-table-note", rows.length > 100 ? `Showing 100 of ${rows.length}.` : "");
}

const refreshMatchesSoon = debounce(() => { const records = contactRecords(); renderMatches(records); renderSegList(records, fieldCatalog(records)); }, 150);
function segChanged(rerender) {
  setText("#seg-status", state.seg.id ? "Unsaved changes." : "");
  if (rerender) renderSegments(); else refreshMatchesSoon();
}

$("#seg-name").addEventListener("input", () => { state.seg.name = $("#seg-name").value; segChanged(false); });
$("#seg-desc").addEventListener("input", () => { state.seg.description = $("#seg-desc").value; segChanged(false); });
$("#seg-match").addEventListener("change", () => { state.seg.match = $("#seg-match").value; segChanged(false); });
$("#seg-add-rule").addEventListener("click", () => {
  const last = state.seg.rules[state.seg.rules.length - 1];
  state.seg.rules.push({ field: last ? last.field : "country", op: "is", value: "" });
  segChanged(true);
});
$("#seg-new").addEventListener("click", () => { state.seg = blankSegment(); setText("#seg-status", ""); renderSegments(); $("#seg-name").focus(); });

function saveSegment() {
  const s = state.seg;
  s.name = s.name.trim() || "Untitled segment";
  s.rules = s.rules.filter(Segments.isComplete);
  if (!s.id) s.id = crypto.randomUUID ? crypto.randomUUID() : String(Date.now());
  const i = state.segments.findIndex((x) => x.id === s.id);
  if (i >= 0) state.segments[i] = structuredClone(s); else state.segments.push(structuredClone(s));
  store(SEG_KEY, state.segments);
  fillAudience();
  setText("#seg-status", `Saved “${s.name}”.`);
  renderSegments();
}
$("#seg-save").addEventListener("click", saveSegment);

$("#seg-delete").addEventListener("click", () => {
  if (!state.seg.id || !confirm(`Delete the segment “${state.seg.name}”? Contacts are not affected.`)) return;
  state.segments = state.segments.filter((x) => x.id !== state.seg.id);
  store(SEG_KEY, state.segments);
  state.seg = null; fillAudience(); renderSegments();
});

$("#seg-export").addEventListener("click", () => {
  const rows = matching(state.seg, contactRecords());
  const cols = ["email", "first_name", "last_name", "company", "country", "title", "send_language", "emails_sent", "last_emailed"];
  const quote = (v) => { const s = String(v ?? ""); return /[",\n\r]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s; };
  const csv = [cols.join(","), ...rows.map((r) => cols.map((c) => quote(r.record[c])).join(","))].join("\r\n");
  const name = (state.seg.name || "segment").replace(/[^\w-]+/g, "-").toLowerCase();
  download(`${name}.csv`, "\ufeff" + csv, "text/csv;charset=utf-8");
});

$("#seg-use").addEventListener("click", () => {
  if (!state.seg.id || $("#seg-status").textContent === "Unsaved changes.") saveSegment();
  $("#audience").value = state.seg.id;
  audienceChanged();
  location.hash = "#send";
});

// ---------- AI
function aiProfile() {
  const records = contactRecords();
  return { total: records.length, fields: fieldCatalog(records).map(({ group, ...f }) => f) };
}

async function askAi(mode, button) {
  setText("#ai-error", "");
  if (!state.contacts.length) { setText("#ai-error", "Import contacts first (Contacts page)."); return null; }
  busy(button, true, mode === "build" ? "Building…" : "Thinking…");
  try {
    const r = await api("/api/segments/ai", { method: "POST", json: { mode, prompt: $("#ai-prompt").value, profile: aiProfile() } });
    return r.segments;
  } catch (err) { setText("#ai-error", err.message); return null; }
  finally { busy(button, false); }
}

$("#ai-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  if (!$("#ai-prompt").value.trim()) { setText("#ai-error", "Describe who you want to reach."); $("#ai-prompt").focus(); return; }
  const segs = await askAi("build", $("#ai-build"));
  if (!segs) return;
  state.seg = { id: "", ...segs[0] };
  renderSegments();
  setText("#seg-status", "Built by AI. Check the rules and the matching contacts, then save.");
  $(".seg-editor").scrollIntoView({ behavior: "smooth", block: "start" });
});
$("#ai-prompt").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing && e.keyCode !== 229) {
    e.preventDefault(); $("#ai-form").requestSubmit();
  }
});

$("#ai-suggest").addEventListener("click", async () => {
  const segs = await askAi("suggest", $("#ai-suggest"));
  if (!segs) return;
  state.suggestions = segs;
  renderSuggestions();
});

function renderSuggestions() {
  const box = $("#ai-suggestions");
  box.replaceChildren();
  const records = contactRecords(), fields = fieldCatalog(records);
  state.suggestions.forEach((s, i) => {
    const card = el("article", null, "suggestion");
    const head = el("div", null, "seg-item-head");
    head.append(el("h4", s.name), el("span", plural(matching(s, records).length, "contact"), "count-pill"));
    const actions = el("div", null, "row");
    const open = el("button", "Open in editor", "btn btn-xs"); open.type = "button";
    open.addEventListener("click", () => { state.seg = { id: "", ...structuredClone(s) }; renderSegments(); setText("#seg-status", "Suggested by AI. Review, then save."); });
    const save = el("button", "Save", "btn btn-xs btn-primary"); save.type = "button";
    save.addEventListener("click", () => {
      state.seg = { id: "", ...structuredClone(s) }; saveSegment();
      state.suggestions.splice(i, 1); renderSuggestions();
    });
    actions.append(open, save);
    card.append(head, el("p", s.description, "small"), el("p", describeSegment(s, fields), "muted tiny rule-summary"), actions);
    box.append(card);
  });
}

async function checkContent() {
  const button = $("#dv-check-content");
  busy(button, true, "Checking…");
  $("#dv-content-status").hidden = true;
  try {
    dv.content = await api("/api/deliverability/content", { method: "POST", json: { template: state.template, campaign: campaignName() } });
    saveDv(); renderDeliverability();
  } catch (err) { $("#dv-content-status").hidden = false; status("#dv-content-status", err.message, "bad"); }
  finally { busy(button, false); }
}

// Warm-up: 50 emails on day one, doubling each day. Counted from this browser's logs.
function warmupAllowance() {
  if (!guards.warmup) return Infinity;
  if (!guards.warmupStart) { guards.warmupStart = today(); store("polymail:guards", guards); }
  const days = Math.max(0, Math.round((Date.parse(today()) - Date.parse(guards.warmupStart)) / 86400000));
  const limit = Math.min(50 * 2 ** days, 100000);
  const sentToday = state.log.filter((r) => r.status === "sent" && String(r.timestamp).startsWith(today())).length;
  return Math.max(0, limit - sentToday);
}

function renderGuards() {
  $("#dv-max-bounce").value = guards.maxBounce;
  $("#dv-max-blocks").value = guards.maxBlocks;
  $("#dv-warmup").checked = guards.warmup;
  const left = warmupAllowance();
  setText("#dv-warmup-line", guards.warmup ? `Today's warm-up allowance: ${left} more ${left === 1 ? "email" : "emails"} (started ${guards.warmupStart}).` : "");
}
function saveGuards() {
  guards.maxBounce = Math.min(20, Math.max(1, Number($("#dv-max-bounce").value) || 5));
  guards.maxBlocks = Math.min(50, Math.max(1, Math.round(Number($("#dv-max-blocks").value) || 3)));
  const wasOn = guards.warmup;
  guards.warmup = $("#dv-warmup").checked;
  if (guards.warmup && !wasOn) guards.warmupStart = today();
  store("polymail:guards", guards); renderGuards();
}
["#dv-max-bounce", "#dv-max-blocks", "#dv-warmup"].forEach((s) => $(s).addEventListener("change", saveGuards));

$("#dv-check-domain").addEventListener("click", checkDomain);
$("#dv-check-list").addEventListener("click", checkList);
$("#dv-check-content").addEventListener("click", checkContent);
$("#dv-run-all").addEventListener("click", async () => {
  const b = $("#dv-run-all");
  busy(b, true, "Running…");
  try { await Promise.all([checkDomain(), checkContent(), state.contacts.length ? checkList() : null]); } finally { busy(b, false); }
});
$("#dv-selector").value = load("polymail:dkim-selector", "");

function bounceRate() {
  const sent = state.log.filter((r) => r.status === "sent").length;
  const bounced = state.log.filter((r) => r.status === "bounced").length;
  return { sample: sent + bounced, rate: sent + bounced ? (100 * bounced) / (sent + bounced) : 0 };
}

// ---------- audience on the Send page
function fillAudience() {
  const select = $("#audience");
  const current = select.value || load("polymail:audience", "");
  select.replaceChildren(el("option", "All contacts"));
  select.firstChild.value = "";
  state.segments.forEach((s) => { const o = el("option", s.name); o.value = s.id; select.append(o); });
  select.value = state.segments.some((s) => s.id === current) ? current : "";
}
function audienceSegment() { return state.segments.find((s) => s.id === $("#audience").value) || null; }
function audienceContacts() {
  const seg = audienceSegment();
  if (!seg) return state.contacts;
  return matching(seg, contactRecords()).map((r) => r.contact);
}
function audienceChanged() {
  store("polymail:audience", $("#audience").value);
  updateSendStats();
}
$("#audience").addEventListener("change", audienceChanged);

// ------------------------------------------------------------------ sending
$("#pause").addEventListener("click", () => {
  state.pauseRequested = true;
  setText("#send-status", "Pausing after the current batch…");
});

$("#start").addEventListener("click", async () => {
  setText("#send-error", "");
  const campaign = campaignName();
  if (!campaign) { setText("#send-error", "Give the campaign a name first."); return; }
  if (!state.contacts.length) { setText("#send-error", "Import contacts first (Contacts page)."); return; }
  const dryRun = $("#dry-run").checked;
  if (!dryRun && !senderReady()) { setText("#send-error", "Set up the sender first (Sender page)."); return; }
  const sent = sentSet(), blocked = suppressedSet();
  const audience = audienceContacts();
  if (!audience.length) { setText("#send-error", "No contact matches the selected segment."); return; }
  const now = () => new Date().toISOString().replace(/\.\d+Z$/, "+00:00");
  // Suppressed addresses are logged here and never leave the browser.
  audience.forEach((c) => {
    if (blocked.has(lower(c.email)) && !state.log.some((r) => lower(r.email) === lower(c.email) && r.status === "skipped-suppressed")) {
      state.log.push({ timestamp: now(), campaign, email: c.email, status: "skipped-suppressed", error: "on the do-not-email list", source: c.source });
    }
  });
  const queue = audience.filter((c) => !sent.has(lower(c.email)) && !blocked.has(lower(c.email)))
    .map(({ chosen, reason, ...contact }) => contact);
  if (!queue.length) { saveLog(); renderLog(); updateSendStats(); setText("#send-status", "Nothing left to send in this campaign."); return; }

  if (!dryRun) {
    const allowance = warmupAllowance();
    if (allowance === 0) { setText("#send-status", "Warm-up limit reached for today. Continue tomorrow, or turn warm-up off on the Deliverability page."); return; }
    if (queue.length > allowance) queue.splice(allowance);
    const notes = [];
    if (allowance !== Infinity) notes.push(`Warm-up: today's limit is ${allowance} more emails.`);
    const undeliverable = new Set((dv.list || []).filter((r) => r.verdict === "undeliverable").map((r) => lower(r.email)));
    const risky = queue.filter((c) => undeliverable.has(lower(c.email))).length;
    if (risky) notes.push(`Warning: ${plural(risky, "address", "addresses")} in this send failed the list check and will likely bounce. Cancel and use "Add undeliverable to Do not email" on the Deliverability page.`);
    if (!dv.list) notes.push("The list has not been checked for bad addresses (Deliverability page).");
    if (dv.domain && dv.domain.checks.some((c) => c.status === "fail")) notes.push("Your domain authentication has failing checks: emails may be junked.");
    const seg = audienceSegment();
    const typed = prompt(`Send ${queue.length} real emails for “${campaign}”${seg ? ` to the segment “${seg.name}”` : ""} from ${state.config.sender ? state.config.sender.from_email : "?"}?\n${notes.length ? "\n" + notes.join("\n") + "\n" : ""}\nType SEND to confirm.`);
    if (typed !== "SEND") { setText("#send-status", "Not started."); return; }
  }

  state.sending = true; state.pauseRequested = false;
  $("#start").hidden = true; $("#pause").hidden = false; $("#campaign").disabled = true; $("#dry-run").disabled = true; $("#audience").disabled = true;
  const batchSize = Math.max(1, state.config.batch_size || 20);
  const gapMs = dryRun || !state.config.rate_per_minute ? 0 : 60000 / state.config.rate_per_minute;
  let done = 0, blocksInARow = 0;
  try {
    while (queue.length && !state.pauseRequested) {
      const batch = queue.slice(0, batchSize);
      setText("#send-status", `${dryRun ? "Dry run" : "Sending"}: ${done} done, ${queue.length} to go…`);
      let r;
      try {
        r = await api("/api/send", { method: "POST", json: { campaign, dry_run: dryRun, contacts: batch, template: state.template,
          options: options(), stop_after_blocks: guards.maxBlocks, blocks_in_a_row: blocksInARow } });
      } catch (err) {
        if (err.network || err.unknownOutcome) {
          throw new Error(`${err.message} Some emails of the last batch may have gone out. Check your mailbox's Sent folder before pressing Start again (up to ${batch.length} addresses from ${batch[0].email}).`);
        }
        throw err;
      }
      r.results.forEach((row) => state.log.push(row));
      queue.splice(0, r.processed);
      done += r.processed;
      blocksInARow = Number(r.blocks_in_a_row) || 0;
      const hard = r.results.filter((row) => row.status === "bounced" && row.bounce === "hard").map((row) => row.email);
      if (hard.length) addToSuppression(hard);
      saveLog(); renderLog(); updateSendStats();
      if (r.stopped) throw new Error(`Stopped: ${r.stopped}`);
      const br = bounceRate();
      if (!dryRun && br.sample >= 20 && br.rate > guards.maxBounce) {
        throw new Error(`Paused: ${br.rate.toFixed(1)}% of this campaign bounced (limit ${guards.maxBounce}%). A high bounce rate damages your sender reputation. Check the list on the Deliverability page before continuing.`);
      }
      if (!dryRun && warmupAllowance() === 0 && queue.length) { state.pauseRequested = true; toast("Warm-up limit for today reached"); }
      if (queue.length && gapMs) await sleep(gapMs);
    }
    setText("#send-status", queue.length ? `Paused. ${queue.length} left; press Continue.` :
      `${dryRun ? "Dry run finished: every email was built, none was sent." : "Finished."} Download the log to keep a copy.`);
    if (!queue.length) toast(dryRun ? "Dry run finished" : "Campaign sent");
  } catch (err) {
    setText("#send-error", err.message);
    setText("#send-status", `Paused with ${queue.length} left.`);
  } finally {
    state.sending = false;
    $("#start").hidden = false; $("#pause").hidden = true; $("#campaign").disabled = false; $("#dry-run").disabled = false; $("#audience").disabled = false;
    setText("#start-label", queue.length ? "Continue" : "Start");
  }
});

window.addEventListener("beforeunload", (e) => { if (state.sending) { e.preventDefault(); e.returnValue = ""; } });

boot();
