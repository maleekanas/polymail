"""Audience segments: rules over contact attributes, imported behaviour columns and send history.

A segment is plain data, so it can live in a YAML file for the command line, in the browser for the web
app, or come back from the AI helper (which is validated with :func:`clean_segment` like anything else):

    name: German buyers not emailed this month
    match: all            # all = every rule must hold, any = at least one
    rules:
      - {field: country, op: in, value: [DE, AT, CH]}
      - {field: title, op: contains, value: purchas}
      - {field: last_emailed, op: not_within_last_days, value: 30}

``public/segments.js`` implements the same evaluation for the browser; ``tests/segment_cases.json`` is run
against both so they cannot drift apart.
"""
from __future__ import annotations

import csv
import datetime as dt
import re
from pathlib import Path
from typing import Any, Iterable

from polymail.importers import Contact

MAX_RULES = 20
MAX_NAME = 80
MAX_DESCRIPTION = 300
MAX_VALUE = 200
MAX_LIST = 50
MAX_DAYS = 36500

# op -> kind of value it takes: text, list, number, days, date or none
OPERATORS: dict[str, str] = {
    "is": "text", "is_not": "text", "contains": "text", "not_contains": "text",
    "starts_with": "text", "ends_with": "text",
    "in": "list", "not_in": "list",
    "gt": "number", "gte": "number", "lt": "number", "lte": "number",
    "within_last_days": "days", "not_within_last_days": "days",
    "before": "date", "after": "date",
    "is_set": "none", "is_not_set": "none", "is_true": "none", "is_false": "none",
}

# Fields every contact has, with the type the rule builder and the AI helper should assume.
BUILTIN_FIELDS: dict[str, str] = {
    "email": "text", "email_domain": "text", "first_name": "text", "last_name": "text", "full_name": "text",
    "company": "text", "country": "text", "title": "text", "language": "text", "send_language": "text",
    "source": "text", "emails_sent": "number", "campaigns": "text", "last_emailed": "date",
    "failed_sends": "number", "unsubscribed": "bool",
}
# Never shown to the AI helper as example values: they identify people.
PERSONAL_FIELDS = {"email", "first_name", "last_name", "full_name"}

TRUTHY = {"1", "true", "yes", "y", "on", "x"}
_NUMBER = re.compile(r"^[+-]?\d+(?:[.,]\d+)?$")
_DATE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})")
_FIELD = re.compile(r"^[^\x00-\x1f\x7f]{1,100}$")


class SegmentError(ValueError):
    pass


# --------------------------------------------------------------------------- value parsing
def _text(value: Any) -> str:
    return str(value if value is not None else "").strip().lower()


def as_number(value: Any) -> float | None:
    s = str(value if value is not None else "").strip().replace(" ", "").rstrip("%")
    if not _NUMBER.match(s):
        return None
    return float(s.replace(",", "."))


def as_date(value: Any) -> dt.date | None:
    m = _DATE.match(str(value if value is not None else "").strip())
    if not m:
        return None
    try:
        return dt.date(int(m[1]), int(m[2]), int(m[3]))
    except ValueError:
        return None


# --------------------------------------------------------------------------- evaluation
def rule_matches(rule: dict[str, Any], record: dict[str, Any], today: dt.date) -> bool:
    op, value = rule["op"], rule.get("value")
    raw = record.get(rule["field"], "")
    field = _text(raw)
    if op == "is_set":
        return field != ""
    if op == "is_not_set":
        return field == ""
    if op == "is_true":
        return field in TRUTHY
    if op == "is_false":
        return field not in TRUTHY
    if op in ("in", "not_in"):
        found = field in {_text(v) for v in value or []}
        return found if op == "in" else not found
    if op in ("gt", "gte", "lt", "lte"):
        a, b = as_number(raw), as_number(value)
        if a is None or b is None:
            return False
        return {"gt": a > b, "gte": a >= b, "lt": a < b, "lte": a <= b}[op]
    if op in ("within_last_days", "not_within_last_days"):
        when = as_date(raw)
        within = when is not None and (today - when).days <= int(value)
        return within if op == "within_last_days" else not within
    if op in ("before", "after"):
        a, b = as_date(raw), as_date(value)
        if a is None or b is None:
            return False
        return a < b if op == "before" else a > b
    needle = _text(value)
    if op == "is":
        return field == needle
    if op == "is_not":
        return field != needle
    if op == "contains":
        return needle in field
    if op == "not_contains":
        return needle not in field
    if op == "starts_with":
        return field.startswith(needle)
    if op == "ends_with":
        return field.endswith(needle)
    raise SegmentError(f"unknown operator {op!r}")


def segment_matches(segment: dict[str, Any], record: dict[str, Any], today: dt.date | None = None) -> bool:
    """True when the record belongs to the segment. A segment with no rules matches everyone."""
    today = today or dt.date.today()
    rules = segment.get("rules") or []
    if not rules:
        return True
    results = (rule_matches(r, record, today) for r in rules)
    return any(results) if segment.get("match") == "any" else all(results)


# --------------------------------------------------------------------------- validation
def clean_segment(data: Any, known_fields: Iterable[str] | None = None) -> dict[str, Any]:
    """Validate a segment from a file, the browser or the AI helper; returns a normalised copy."""
    if not isinstance(data, dict):
        raise SegmentError("a segment must be an object with name, match and rules")
    name = str(data.get("name") or "").strip()[:MAX_NAME] or "Untitled segment"
    description = str(data.get("description") or "").strip()[:MAX_DESCRIPTION]
    match = str(data.get("match") or "all").strip().lower()
    if match not in ("all", "any"):
        raise SegmentError(f"segment '{name}': match must be 'all' or 'any'")
    rules = data.get("rules") or []
    if not isinstance(rules, list):
        raise SegmentError(f"segment '{name}': rules must be a list")
    if len(rules) > MAX_RULES:
        raise SegmentError(f"segment '{name}': at most {MAX_RULES} rules")
    allowed = set(known_fields) if known_fields is not None else None
    return {"name": name, "description": description, "match": match,
            "rules": [_clean_rule(r, name, allowed) for r in rules]}


def _clean_rule(rule: Any, segment: str, allowed: set[str] | None) -> dict[str, Any]:
    if not isinstance(rule, dict):
        raise SegmentError(f"segment '{segment}': each rule needs field, op and value")
    field = str(rule.get("field") or "").strip()
    op = str(rule.get("op") or "").strip().lower()
    if not _FIELD.match(field):
        raise SegmentError(f"segment '{segment}': a rule has no field")
    if allowed is not None and field not in allowed:
        raise SegmentError(f"segment '{segment}': unknown field '{field}'")
    if op not in OPERATORS:
        raise SegmentError(f"segment '{segment}': unknown operator '{op}' (use one of: {', '.join(OPERATORS)})")
    kind, value = OPERATORS[op], rule.get("value")
    if kind == "none":
        return {"field": field, "op": op}
    if kind == "list":
        items = value if isinstance(value, list) else re.split(r"[,\n]", str(value or ""))
        items = [str(v).strip()[:MAX_VALUE] for v in items if str(v).strip()][:MAX_LIST]
        if not items:
            raise SegmentError(f"segment '{segment}': '{field} {op}' needs at least one value")
        return {"field": field, "op": op, "value": items}
    if isinstance(value, list):
        value = value[0] if value else ""
    text = str(value if value is not None else "").strip()[:MAX_VALUE]
    if kind == "number" and as_number(text) is None:
        raise SegmentError(f"segment '{segment}': '{field} {op}' needs a number, not '{text}'")
    if kind == "days":
        if not text.isdigit() or int(text) > MAX_DAYS:
            raise SegmentError(f"segment '{segment}': '{field} {op}' needs a whole number of days")
        text = str(int(text))
    if kind == "date" and as_date(text) is None:
        raise SegmentError(f"segment '{segment}': '{field} {op}' needs a date as YYYY-MM-DD")
    return {"field": field, "op": op, "value": text}


# --------------------------------------------------------------------------- records
def engagement_from_logs(rows: Iterable[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Per address (lower case): emails sent, campaigns, last sent date and failures, from send-log rows."""
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        email = str(row.get("email") or "").strip().lower()
        status = row.get("status")
        if not email or status not in ("sent", "failed"):
            continue
        item = out.setdefault(email, {"emails_sent": 0, "failed_sends": 0, "campaigns": [], "last_emailed": ""})
        if status == "failed":
            item["failed_sends"] += 1
            continue
        item["emails_sent"] += 1
        campaign = str(row.get("campaign") or "")
        if campaign and campaign not in item["campaigns"]:
            item["campaigns"].append(campaign)
        day = str(row.get("timestamp") or "")[:10]
        if as_date(day) and day > item["last_emailed"]:
            item["last_emailed"] = day
    return out


def read_log_rows(folder: Path) -> list[dict[str, str]]:
    """Every row of every send log (CSV) in a folder."""
    rows: list[dict[str, str]] = []
    if folder.is_dir():
        for path in sorted(folder.glob("*.csv")):
            with path.open(newline="", encoding="utf-8-sig") as handle:
                rows.extend(csv.DictReader(handle))
    return rows


def contact_record(contact: Contact, send_language: str = "", engagement: dict[str, Any] | None = None,
                   unsubscribed: bool = False) -> dict[str, str]:
    """The flat field -> value view of a contact that rules are evaluated against."""
    engagement = engagement or {}
    record = {str(k): str(v) for k, v in contact.extra.items()}
    record.update({
        "email": contact.email, "email_domain": contact.email.rsplit("@", 1)[-1].lower(),
        "first_name": contact.first_name, "last_name": contact.last_name, "full_name": contact.full_name,
        "company": contact.company, "country": contact.country, "title": contact.title,
        "language": contact.language, "send_language": send_language, "source": contact.source,
        "emails_sent": str(engagement.get("emails_sent", 0)),
        "failed_sends": str(engagement.get("failed_sends", 0)),
        "campaigns": ", ".join(engagement.get("campaigns", [])),
        "last_emailed": engagement.get("last_emailed", ""),
        "unsubscribed": "true" if unsubscribed else "false",
    })
    return record


def describe(segment: dict[str, Any]) -> str:
    """One readable line, e.g. 'country in DE, AT and emails_sent < 3'."""
    words = {"is": "is", "is_not": "is not", "contains": "contains", "not_contains": "does not contain",
             "starts_with": "starts with", "ends_with": "ends with", "in": "is one of", "not_in": "is none of",
             "gt": ">", "gte": ">=", "lt": "<", "lte": "<=", "within_last_days": "within the last",
             "not_within_last_days": "not within the last", "before": "before", "after": "after",
             "is_set": "is set", "is_not_set": "is empty", "is_true": "is yes", "is_false": "is no"}
    parts = []
    for r in segment.get("rules") or []:
        value = r.get("value")
        shown = ", ".join(value) if isinstance(value, list) else (value or "")
        if r["op"].endswith("_days"):
            shown += " days"
        parts.append(f"{r['field']} {words[r['op']]} {shown}".strip())
    return f" {'or' if segment.get('match') == 'any' else 'and'} ".join(parts) or "everyone"


def load_segment(spec: str) -> dict[str, Any]:
    """Read ``file.yaml`` (one segment) or ``file.yaml#Name`` (one of a ``segments:`` list)."""
    import yaml

    path, _, wanted = spec.partition("#")
    try:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise SegmentError(f"segment file not found: {path}") from exc
    except yaml.YAMLError as exc:
        raise SegmentError(f"{path} is not valid YAML or JSON: {exc}") from exc
    if isinstance(data, dict) and isinstance(data.get("segments"), list):
        items = [clean_segment(s) for s in data["segments"]]
        if not wanted and len(items) == 1:
            return items[0]
        for item in items:
            if item["name"].lower() == wanted.strip().lower():
                return item
        names = ", ".join(i["name"] for i in items)
        raise SegmentError(f"pick a segment with {path}#NAME (found: {names})" if not wanted
                           else f"no segment named '{wanted}' in {path} (found: {names})")
    return clean_segment(data)
