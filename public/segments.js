/* Audience segment rules, evaluated in the browser. Mirrors polymail/segments.py; tests/segment_cases.json
   runs against both so they agree. Works as a plain <script> (window.Segments) and under Node (module.exports). */
(function (root) {
  "use strict";

  const OPERATORS = {
    is: "text", is_not: "text", contains: "text", not_contains: "text", starts_with: "text", ends_with: "text",
    in: "list", not_in: "list",
    gt: "number", gte: "number", lt: "number", lte: "number",
    within_last_days: "days", not_within_last_days: "days",
    before: "date", after: "date",
    is_set: "none", is_not_set: "none", is_true: "none", is_false: "none",
  };

  const OP_LABELS = {
    is: "is", is_not: "is not", contains: "contains", not_contains: "does not contain",
    starts_with: "starts with", ends_with: "ends with", in: "is one of", not_in: "is none of",
    gt: "is more than", gte: "is at least", lt: "is less than", lte: "is at most",
    within_last_days: "within the last … days", not_within_last_days: "not within the last … days",
    before: "is before", after: "is after", is_set: "has a value", is_not_set: "is empty",
    is_true: "is yes", is_false: "is no",
  };

  const OPS_BY_TYPE = {
    text: ["is", "is_not", "contains", "not_contains", "starts_with", "ends_with", "in", "not_in", "is_set", "is_not_set"],
    number: ["gt", "gte", "lt", "lte", "is", "is_not", "is_set", "is_not_set"],
    date: ["within_last_days", "not_within_last_days", "before", "after", "is_set", "is_not_set"],
    bool: ["is_true", "is_false"],
  };

  const TRUTHY = new Set(["1", "true", "yes", "y", "on", "x"]);
  const NUMBER = /^[+-]?\d+(?:[.,]\d+)?$/;
  const DATE = /^(\d{4})-(\d{2})-(\d{2})/;
  const DAY_MS = 86400000;

  function text(v) { return String(v ?? "").trim().toLowerCase(); }

  function asNumber(v) {
    const s = String(v ?? "").trim().replace(/ /g, "").replace(/%+$/, "");
    return NUMBER.test(s) ? Number(s.replace(",", ".")) : null;
  }

  // Day number (days since 1970-01-01) of a YYYY-MM-DD prefix, or null when it is not a real date.
  function asDay(v) {
    const m = DATE.exec(String(v ?? "").trim());
    if (!m) return null;
    const y = +m[1], mo = +m[2], d = +m[3];
    const t = Date.UTC(y, mo - 1, d);
    const back = new Date(t);
    if (back.getUTCFullYear() !== y || back.getUTCMonth() !== mo - 1 || back.getUTCDate() !== d) return null;
    return Math.round(t / DAY_MS);
  }

  function todayDay(today) {
    if (typeof today === "string") return asDay(today);
    const n = today instanceof Date ? today : new Date();
    return Math.round(Date.UTC(n.getFullYear(), n.getMonth(), n.getDate()) / DAY_MS);
  }

  function ruleMatches(rule, record, today) {
    const op = rule.op, value = rule.value;
    const raw = record[rule.field] ?? "";
    const field = text(raw);
    switch (op) {
      case "is_set": return field !== "";
      case "is_not_set": return field === "";
      case "is_true": return TRUTHY.has(field);
      case "is_false": return !TRUTHY.has(field);
      case "in": case "not_in": {
        const found = (Array.isArray(value) ? value : []).some((v) => text(v) === field);
        return op === "in" ? found : !found;
      }
      case "gt": case "gte": case "lt": case "lte": {
        const a = asNumber(raw), b = asNumber(value);
        if (a === null || b === null) return false;
        return op === "gt" ? a > b : op === "gte" ? a >= b : op === "lt" ? a < b : a <= b;
      }
      case "within_last_days": case "not_within_last_days": {
        const when = asDay(raw);
        const within = when !== null && todayDay(today) - when <= Number(value);
        return op === "within_last_days" ? within : !within;
      }
      case "before": case "after": {
        const a = asDay(raw), b = asDay(value);
        if (a === null || b === null) return false;
        return op === "before" ? a < b : a > b;
      }
    }
    const needle = text(value);
    switch (op) {
      case "is": return field === needle;
      case "is_not": return field !== needle;
      case "contains": return field.includes(needle);
      case "not_contains": return !field.includes(needle);
      case "starts_with": return field.startsWith(needle);
      case "ends_with": return field.endsWith(needle);
    }
    throw new Error(`unknown operator ${op}`);
  }

  // A rule that is still being typed (no field, or a value-taking operator with no value) is ignored.
  function isComplete(rule) {
    if (!rule || !rule.field || !OPERATORS[rule.op]) return false;
    const kind = OPERATORS[rule.op];
    if (kind === "none") return true;
    if (kind === "list") return Array.isArray(rule.value) && rule.value.some((v) => String(v).trim());
    if (kind === "number") return asNumber(rule.value) !== null;
    if (kind === "days") return /^\d+$/.test(String(rule.value ?? "").trim());
    if (kind === "date") return asDay(rule.value) !== null;
    return String(rule.value ?? "").trim() !== "";
  }

  function segmentMatches(segment, record, today) {
    const rules = ((segment && segment.rules) || []).filter(isComplete);
    if (!rules.length) return true;
    return segment.match === "any" ? rules.some((r) => ruleMatches(r, record, today))
      : rules.every((r) => ruleMatches(r, record, today));
  }

  // Per address (lower case): emails sent, campaigns, last sent date and failures, from send-log rows.
  function engagementFromLogs(rows) {
    const out = new Map();
    for (const row of rows) {
      const email = text(row.email);
      if (!email || (row.status !== "sent" && row.status !== "failed")) continue;
      let item = out.get(email);
      if (!item) { item = { emails_sent: 0, failed_sends: 0, campaigns: [], last_emailed: "" }; out.set(email, item); }
      if (row.status === "failed") { item.failed_sends++; continue; }
      item.emails_sent++;
      const campaign = String(row.campaign || "");
      if (campaign && !item.campaigns.includes(campaign)) item.campaigns.push(campaign);
      const day = String(row.timestamp || "").slice(0, 10);
      if (asDay(day) !== null && day > item.last_emailed) item.last_emailed = day;
    }
    return out;
  }

  function contactRecord(contact, engagement, unsubscribed) {
    const e = engagement || {};
    const email = String(contact.email || "");
    const record = {};
    Object.entries(contact.extra || {}).forEach(([k, v]) => { record[k] = String(v ?? ""); });
    Object.assign(record, {
      email, email_domain: email.split("@").pop().toLowerCase(),
      first_name: contact.first_name || "", last_name: contact.last_name || "",
      full_name: [contact.first_name, contact.last_name].filter(Boolean).join(" "),
      company: contact.company || "", country: contact.country || "", title: contact.title || "",
      language: contact.language || "", send_language: contact.chosen || "", source: contact.source || "",
      emails_sent: String(e.emails_sent || 0), failed_sends: String(e.failed_sends || 0),
      campaigns: (e.campaigns || []).join(", "), last_emailed: e.last_emailed || "",
      unsubscribed: unsubscribed ? "true" : "false",
    });
    return record;
  }

  // Guess a column's type from its values: bool, number, date or text.
  function inferType(values) {
    const filled = values.map((v) => String(v ?? "").trim()).filter(Boolean);
    if (!filled.length) return "text";
    const share = (test) => filled.filter(test).length / filled.length;
    if (share((v) => TRUTHY.has(v.toLowerCase()) || ["0", "false", "no", "n", "off"].includes(v.toLowerCase())) >= 0.95
      && new Set(filled.map((v) => v.toLowerCase())).size <= 4) return "bool";
    if (share((v) => asNumber(v) !== null) >= 0.9) return "number";
    if (share((v) => asDay(v) !== null) >= 0.9) return "date";
    return "text";
  }

  const api = { OPERATORS, OP_LABELS, OPS_BY_TYPE, ruleMatches, segmentMatches, isComplete, engagementFromLogs,
    contactRecord, inferType, asNumber, asDay };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else root.Segments = api;
})(typeof self !== "undefined" ? self : this);
