"""Deliverability: checks that help more of your emails reach the inbox.

* :func:`check_domain` looks up the sending domain's SPF, DKIM, DMARC and MX
  records and compares them with what Gmail, Yahoo and Microsoft require from
  bulk senders.
* :func:`check_addresses` cleans a list before sending: domains that do not
  exist or accept no mail, disposable domains, role accounts and typos such as
  ``gmial.com``. Nothing is sent to the addresses; only DNS is queried.
* :func:`content_report` lints one rendered email: subject, links, images,
  size (Gmail clips at 102 KB), unsubscribe link and postal address.
* :func:`classify_bounce` reads an SMTP rejection: ``hard`` (the address does
  not exist: never email it again), ``soft`` (try another day) or ``block``
  (the receiving server refused the message itself, usually for reputation).

DNS goes over HTTPS (Cloudflare, then Google), so it works inside serverless
functions without any extra package.
"""
from __future__ import annotations

import html as html_lib
import json
import re
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout, as_completed
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any, Callable, Iterable

DOH_URLS = ("https://cloudflare-dns.com/dns-query", "https://dns.google/resolve")
_TYPES = {"A": 1, "CNAME": 5, "MX": 15, "TXT": 16, "AAAA": 28}
_HOSTNAME = re.compile(r"^(?=.{1,253}$)(?!-)[a-z0-9-]{1,63}(?<!-)(\.(?!-)[a-z0-9-]{1,63}(?<!-))+$")
_SELECTOR = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")


# --------------------------------------------------------------------------- DNS over HTTPS
@dataclass
class DnsAnswer:
    status: str  # ok | nxdomain | error
    records: list[str] = field(default_factory=list)


def normalize_domain(value: str) -> str:
    """A lower-case ASCII host name, or "" when the value is not one."""
    value = (value or "").strip().rstrip(".").lower()
    if "@" in value:
        value = value.rsplit("@", 1)[1]
    try:
        value = value.encode("idna").decode("ascii")
    except UnicodeError:
        return ""
    return value if _HOSTNAME.match(value) else ""


def _txt_value(data: str) -> str:
    """TXT answers come as one or more quoted strings: "v=spf1 ..." "more"."""
    parts = re.findall(r'"((?:[^"\\]|\\.)*)"', data)
    return "".join(p.replace('\\"', '"') for p in parts) if parts else data


class Resolver:
    """A small DNS client over HTTPS, with a cache shared by the threads of one process."""

    def __init__(self, urls: Iterable[str] = DOH_URLS, opener: Callable[..., Any] = urllib.request.urlopen,
                 timeout: float = 4.0, ttl: float = 600.0):
        self.urls = [u for u in urls if u.startswith("https://")] or list(DOH_URLS)
        self._open = opener
        self.timeout = timeout
        self.ttl = ttl
        self._cache: dict[tuple[str, str], tuple[float, DnsAnswer]] = {}
        self._lock = threading.Lock()

    def query(self, name: str, rtype: str) -> DnsAnswer:
        key = (name.lower(), rtype)
        with self._lock:
            hit = self._cache.get(key)
            if hit and time.monotonic() - hit[0] < self.ttl:
                return hit[1]
        answer = self._ask(name, rtype)
        if answer.status != "error":
            with self._lock:
                if len(self._cache) > 5000:
                    self._cache.clear()
                self._cache[key] = (time.monotonic(), answer)
        return answer

    def _ask(self, name: str, rtype: str) -> DnsAnswer:
        wanted = _TYPES[rtype]
        for url in self.urls:
            query = urllib.parse.urlencode({"name": name, "type": rtype})
            request = urllib.request.Request(f"{url}?{query}", headers={"Accept": "application/dns-json"})
            try:
                with self._open(request, timeout=self.timeout) as resp:
                    body = json.loads(resp.read().decode())
            except (OSError, ValueError):
                continue
            if not isinstance(body, dict):
                continue
            status = body.get("Status")
            if status == 3:
                return DnsAnswer("nxdomain")
            if status != 0:
                continue  # SERVFAIL, REFUSED...: try the next resolver
            records = [str(a.get("data", "")) for a in body.get("Answer") or []
                       if isinstance(a, dict) and a.get("type") == wanted]
            if rtype == "TXT":
                records = [_txt_value(r) for r in records]
            return DnsAnswer("ok", records)
        return DnsAnswer("error")

    def txt(self, name: str) -> DnsAnswer:
        return self.query(name, "TXT")


_default_resolver: Resolver | None = None


def default_resolver() -> Resolver:
    global _default_resolver
    if _default_resolver is None:
        _default_resolver = Resolver()
    return _default_resolver


# --------------------------------------------------------------------------- reference data
FREE_MAILBOX_DOMAINS = {
    "gmail.com", "googlemail.com", "yahoo.com", "yahoo.fr", "yahoo.co.uk", "yahoo.es", "yahoo.de", "ymail.com",
    "hotmail.com", "hotmail.fr", "hotmail.co.uk", "hotmail.es", "hotmail.de", "outlook.com", "outlook.fr", "live.com",
    "live.fr", "msn.com", "aol.com", "icloud.com", "me.com", "mac.com", "gmx.com", "gmx.de", "gmx.net", "web.de",
    "mail.ru", "yandex.ru", "yandex.com", "proton.me", "protonmail.com", "zoho.com", "orange.fr", "free.fr",
    "laposte.net", "libero.it", "t-online.de", "uol.com.br", "bol.com.br", "qq.com", "163.com", "naver.com",
}

DISPOSABLE_DOMAINS = {
    "mailinator.com", "guerrillamail.com", "guerrillamail.net", "guerrillamail.org", "guerrillamail.biz", "grr.la",
    "sharklasers.com", "10minutemail.com", "10minutemail.net", "tempmail.com", "temp-mail.org", "temp-mail.io",
    "tempmailo.com", "yopmail.com", "yopmail.fr", "yopmail.net", "trashmail.com", "trashmail.de", "getnada.com",
    "nada.email", "dispostable.com", "maildrop.cc", "throwawaymail.com", "fakeinbox.com", "mintemail.com",
    "mohmal.com", "emailondeck.com", "tempail.com", "burnermail.io", "moakt.com", "spamgourmet.com",
    "mailnesia.com", "mytemp.email", "tempr.email", "discard.email", "spam4.me", "mailcatch.com", "tempinbox.com",
    "emailfake.com", "1secmail.com", "1secmail.org", "1secmail.net", "dropmail.me", "inboxkitten.com",
    "mailpoof.com", "mail.tm", "minuteinbox.com", "tempmail.plus", "anonbox.net", "jetable.org",
}

ROLE_LOCAL_PARTS = {
    "abuse", "accounts", "admin", "administrator", "billing", "careers", "compliance", "contact", "contactus",
    "customerservice", "do-not-reply", "donotreply", "enquiries", "enquiry", "finance", "hello", "help",
    "hostmaster", "hr", "info", "inquiries", "it", "jobs", "legal", "mail", "mailer-daemon", "marketing", "media",
    "news", "newsletter", "no-reply", "noreply", "office", "postmaster", "press", "privacy", "recruitment", "root",
    "sales", "security", "spam", "support", "team", "webmaster",
}
# Addresses no person reads: email them and the message bounces or is reported.
UNREADABLE_LOCAL_PARTS = {"abuse", "do-not-reply", "donotreply", "mailer-daemon", "no-reply", "noreply",
                          "postmaster", "hostmaster", "spam", "root"}

DOMAIN_TYPOS = {
    "gmial.com": "gmail.com", "gmal.com": "gmail.com", "gmai.com": "gmail.com", "gamil.com": "gmail.com",
    "gnail.com": "gmail.com", "gmaill.com": "gmail.com", "gmail.co": "gmail.com", "gmail.cm": "gmail.com",
    "gmali.com": "gmail.com", "gmil.com": "gmail.com", "googlemail.co": "googlemail.com",
    "hotmial.com": "hotmail.com", "hotmal.com": "hotmail.com", "hotmai.com": "hotmail.com",
    "hotmail.co": "hotmail.com", "hotmil.com": "hotmail.com", "hotamil.com": "hotmail.com",
    "yahooo.com": "yahoo.com", "yaho.com": "yahoo.com", "yahoo.cm": "yahoo.com", "yhoo.com": "yahoo.com",
    "outlok.com": "outlook.com", "outllok.com": "outlook.com", "outlook.co": "outlook.com", "outloo.com": "outlook.com",
    "iclod.com": "icloud.com", "icloud.co": "icloud.com", "icoud.com": "icloud.com", "aol.co": "aol.com",
    "protonmail.co": "protonmail.com", "live.cm": "live.com",
}
_TLD_TYPOS = {"con": "com", "cmo": "com", "c0m": "com", "comm": "com", "vom": "com", "xom": "com", "ocm": "com",
              "nte": "net", "nett": "net", "ogr": "org", "orgg": "org"}

# Second-level suffixes under which the organizational domain has three labels.
_TWO_LEVEL_SUFFIXES = {
    "co.uk", "org.uk", "ac.uk", "gov.uk", "com.au", "net.au", "org.au", "co.nz", "co.za", "co.jp", "ne.jp",
    "or.jp", "com.br", "net.br", "org.br", "com.mx", "com.ar", "com.tr", "co.in", "net.in", "org.in", "com.sg",
    "com.hk", "com.cn", "com.tw", "co.kr", "co.il", "com.sa", "com.eg", "com.co", "com.pe", "com.my", "co.id",
}

# SMTP host -> (provider name, SPF include it needs when the envelope uses your domain, DKIM selectors to try,
#               whether the provider's own bounce domain is used, so SPF alignment comes from DKIM)
PROVIDERS: list[tuple[tuple[str, ...], str, tuple[str, ...], tuple[str, ...], bool]] = [
    (("gmail.com", "googlemail.com", "google.com"), "Google", ("_spf.google.com",), ("google",), False),
    (("office365.com", "outlook.com"), "Microsoft", ("spf.protection.outlook.com",), ("selector1", "selector2"), False),
    (("sendgrid.net",), "SendGrid", ("sendgrid.net",), ("s1", "s2", "em"), True),
    (("amazonaws.com",), "Amazon SES", ("amazonses.com",), (), True),
    (("mailgun.org", "mailgun.net"), "Mailgun", ("mailgun.org",), ("smtp", "mailo", "k1", "mx", "pic"), True),
    (("brevo.com", "sendinblue.com"), "Brevo", ("spf.brevo.com", "spf.sendinblue.com", "sendinblue.com"),
     ("mail", "brevo1", "brevo2"), True),
    (("postmarkapp.com",), "Postmark", ("spf.mtasv.net",), (), True),
    (("zoho.com", "zoho.eu", "zoho.in", "zohomail.com"), "Zoho", ("zoho.com", "zoho.eu", "zoho.in"), ("zmail",), False),
    (("mail.me.com", "icloud.com"), "iCloud", ("icloud.com",), ("sig1",), False),
]
GENERIC_SELECTORS = ("default", "dkim", "mail", "k1", "selector1", "selector2", "s1", "s2", "google")


def provider_for(smtp_host: str) -> tuple[str, tuple[str, ...], tuple[str, ...], bool] | None:
    host = (smtp_host or "").lower().rstrip(".")
    for suffixes, name, includes, selectors, esp in PROVIDERS:
        if any(host == s or host.endswith("." + s) for s in suffixes):
            return name, includes, selectors, esp
    return None


def organizational_domain(domain: str) -> str:
    labels = domain.split(".")
    keep = 3 if ".".join(labels[-2:]) in _TWO_LEVEL_SUFFIXES else 2
    return ".".join(labels[-keep:])


# --------------------------------------------------------------------------- domain authentication
def _check(id_: str, label: str, status: str, summary: str, record: str = "", fix: str = "",
           details: list[str] | None = None) -> dict[str, Any]:
    return dict(id=id_, label=label, status=status, summary=summary, record=record, fix=fix, details=details or [])


def _spf_terms(record: str) -> list[str]:
    return record.split()[1:]


def _spf_walk(record: str, resolver: Resolver, seen: set[str], budget: list[int]) -> tuple[int, set[str]]:
    """DNS lookups an SPF check needs (RFC 7208 allows 10) and every domain it includes."""
    lookups, includes = 0, set()
    for term in _spf_terms(record):
        mech = term.lstrip("+-~?").lower()
        name = ""
        if mech.startswith("include:"):
            name = mech.split(":", 1)[1]
        elif mech.startswith("redirect="):
            name = mech.split("=", 1)[1]
        elif mech in {"a", "mx", "ptr"} or mech.startswith(("a:", "a/", "mx:", "mx/", "ptr:", "exists:")):
            lookups += 1
            continue
        else:
            continue
        lookups += 1
        includes.add(name)
        if name in seen or budget[0] <= 0 or "%" in name:
            continue
        seen.add(name)
        budget[0] -= 1
        answer = resolver.txt(name)
        nested = [r for r in answer.records if r.lower().startswith("v=spf1")]
        if nested:
            more, names = _spf_walk(nested[0], resolver, seen, budget)
            lookups += more
            includes |= names
    return lookups, includes


def _spf_check(domain: str, resolver: Resolver, provider: tuple | None) -> dict[str, Any]:
    answer = resolver.txt(domain)
    if answer.status == "error":
        return _check("spf", "SPF", "unknown", "Could not look up SPF right now. Try again in a moment.")
    records = [r for r in answer.records if r.lower().startswith("v=spf1")]
    include_hint = f"include:{provider[1][0]} " if provider else "include:<your provider> "
    if not records:
        return _check("spf", "SPF", "fail", f"No SPF record: receivers cannot tell which servers may send for {domain}.",
                      fix=f'Add a TXT record on {domain}: "v=spf1 {include_hint}~all"')
    if len(records) > 1:
        return _check("spf", "SPF", "fail", "Several SPF records: receivers treat this as an error and ignore all of them.",
                      record=" | ".join(records), fix="Merge them into one TXT record that starts with v=spf1.")
    record = records[0]
    details: list[str] = []
    status = "pass"
    terms = [t.lower() for t in _spf_terms(record)]
    all_term = next((t for t in terms if t.lstrip("+-~?") == "all"), "")
    if all_term in {"all", "+all"}:
        return _check("spf", "SPF", "fail", "The record ends with +all: it lets any server on the internet send as you.",
                      record=record, fix="Replace +all with ~all (or -all once everything is listed).")
    if all_term == "?all":
        status = "warn"
        details.append("?all is neutral: it gives receivers no guidance. Use ~all or -all.")
    if not all_term and not any(t.startswith("redirect=") for t in terms):
        status = "warn"
        details.append("The record has no ~all or -all at the end.")
    lookups, includes = _spf_walk(record, resolver, {domain}, [20])
    if lookups > 10:
        return _check("spf", "SPF", "fail", f"The record needs {lookups} DNS lookups; the limit is 10, so SPF fails everywhere.",
                      record=record, fix="Remove services you no longer use, or replace includes with ip4:/ip6: ranges.")
    details.append(f"{lookups} of 10 allowed DNS lookups.")
    if provider:
        name, wanted, _, esp = provider
        if not any(w in includes or any(i.endswith("." + w) for i in includes) for w in wanted):
            if esp:
                details.append(f"{name} sends with its own bounce domain by default, so SPF alignment comes from DKIM. "
                               f"For a custom bounce domain, add include:{wanted[0]}.")
            else:
                status = "warn" if status == "pass" else status
                details.append(f"The record does not include {name} ({wanted[0]}), the server you send through.")
                return _check("spf", "SPF", status, f"SPF is set up but does not authorize {name}.", record=record,
                              fix=f"Add include:{wanted[0]} before the ~all.", details=details)
    summary = "SPF authorizes your sending servers." if status == "pass" else "SPF works but could be stricter."
    return _check("spf", "SPF", status, summary, record=record, details=details)


def _dkim_check(domain: str, resolver: Resolver, provider: tuple | None, selectors: Iterable[str]) -> dict[str, Any]:
    wanted: list[str] = []
    for s in [*selectors, *(provider[2] if provider else ()), *GENERIC_SELECTORS]:
        s = (s or "").strip()
        if s and _SELECTOR.match(s) and s not in wanted:
            wanted.append(s)
    wanted = wanted[:12]
    found: list[tuple[str, str]] = []
    errors = 0
    with ThreadPoolExecutor(max_workers=min(8, len(wanted) or 1)) as pool:
        answers = dict(zip(wanted, pool.map(lambda s: resolver.txt(f"{s}._domainkey.{domain}"), wanted)))
    for selector in wanted:
        answer = answers[selector]
        errors += answer.status == "error"
        for record in answer.records:
            if "p=" in record.replace(" ", "") and ("dkim1" in record.lower() or "k=" in record.lower() or "p=" in record):
                found.append((selector, record))
                break
    if not found:
        tried = ", ".join(wanted[:6]) + ("…" if len(wanted) > 6 else "")
        status = "unknown"
        return _check("dkim", "DKIM", status,
                      "No DKIM key found at the usual selectors." if not errors else "Some DKIM lookups failed.",
                      fix="Turn on DKIM signing at your email provider and publish the record it gives you. "
                          "Already done? Enter its selector: it is the s= value in the DKIM-Signature header of a test email.",
                      details=[f"Selectors tried: {tried}."])
    details, status = [], "pass"
    for selector, record in found:
        key = re.search(r"p=([A-Za-z0-9+/=]*)", record.replace(" ", ""))
        key_len = len(key.group(1)) if key else 0
        if key_len == 0:
            status = "fail"
            details.append(f"Selector {selector}: the key is empty (revoked).")
        elif key_len < 300:
            status = "warn" if status == "pass" else status
            details.append(f"Selector {selector}: 1024-bit key. 2048-bit keys are recommended.")
        else:
            details.append(f"Selector {selector}: 2048-bit key or longer.")
    summary = {"pass": "Messages can be signed with DKIM.", "warn": "DKIM is set up; the key could be stronger.",
               "fail": "A DKIM key is published but revoked."}[status]
    return _check("dkim", "DKIM", status, summary, record=f"{found[0][0]}._domainkey: {found[0][1][:120]}",
                  details=details)


def _dmarc_record(domain: str, resolver: Resolver) -> tuple[str, list[str], bool]:
    """(domain the record was found on, records, lookup failed)."""
    candidates = [domain]
    org = organizational_domain(domain)
    if org != domain:
        candidates.append(org)
    failed = False
    for name in candidates:
        answer = resolver.txt(f"_dmarc.{name}")
        failed |= answer.status == "error"
        records = [r for r in answer.records if r.replace(" ", "").lower().startswith("v=dmarc1")]
        if records:
            return name, records, failed
    return domain, [], failed


def _dmarc_check(domain: str, resolver: Resolver) -> dict[str, Any]:
    where, records, failed = _dmarc_record(domain, resolver)
    if not records:
        if failed:
            return _check("dmarc", "DMARC", "unknown", "Could not look up DMARC right now. Try again in a moment.")
        return _check("dmarc", "DMARC", "fail", "No DMARC record. Gmail, Yahoo and Microsoft require one from bulk senders.",
                      fix=f'Add a TXT record on _dmarc.{domain}: "v=DMARC1; p=none; rua=mailto:dmarc@{domain}". '
                          "Move to p=quarantine once the reports look clean.")
    if len(records) > 1:
        return _check("dmarc", "DMARC", "fail", "Several DMARC records: receivers ignore all of them.",
                      record=" | ".join(records), fix="Keep a single v=DMARC1 record.")
    record = records[0]
    tags = {k.strip().lower(): v.strip() for k, _, v in (p.partition("=") for p in record.split(";")) if k.strip()}
    policy = tags.get("p", "").lower()
    details = [] if where == domain else [f"Inherited from {where}."]
    if "rua" not in tags:
        details.append("Add rua=mailto:… to receive daily reports of who sends as your domain.")
    if tags.get("pct") and tags["pct"] != "100":
        details.append(f"The policy applies to {tags['pct']}% of failing messages only.")
    if policy in {"quarantine", "reject"}:
        return _check("dmarc", "DMARC", "pass", f"DMARC is enforced (p={policy}): spoofed mail is blocked.",
                      record=record, details=details)
    if policy == "none":
        return _check("dmarc", "DMARC", "warn", "DMARC is in monitoring mode (p=none). That meets the bulk-sender "
                      "rules; p=quarantine protects your name better.", record=record,
                      fix="Once reports show only your own services, change p=none to p=quarantine.", details=details)
    return _check("dmarc", "DMARC", "fail", "The DMARC record has no valid p= policy.", record=record,
                  fix="Set p=none, p=quarantine or p=reject.", details=details)


def _mx_check(domain: str, resolver: Resolver) -> dict[str, Any]:
    status = domain_mail_status(domain, resolver)
    if status == "ok":
        return _check("mx", "Replies (MX)", "pass", f"{domain} receives email, so replies and bounce reports arrive.")
    if status == "error":
        return _check("mx", "Replies (MX)", "unknown", "Could not look up MX right now.")
    return _check("mx", "Replies (MX)", "warn", f"{domain} does not receive email: replies are lost, and some receivers "
                  "distrust senders that cannot receive.", fix="Add MX records for your mailbox provider, or reply from "
                  "an address that receives mail (Reply-to).")


def check_domain(from_email: str, *, smtp_host: str = "", dkim_selectors: Iterable[str] = (),
                 one_click_unsubscribe: bool | None = None, resolver: Resolver | None = None) -> dict[str, Any]:
    resolver = resolver or default_resolver()
    domain = normalize_domain(from_email)
    if not domain:
        raise ValueError("Enter a From address with a valid domain first.")
    provider = provider_for(smtp_host)
    checks: list[dict[str, Any]] = []
    free = domain in FREE_MAILBOX_DOMAINS
    if free:
        own_server = provider is not None and provider_for(f"smtp.{domain}") == provider
        if own_server or (smtp_host or "").lower().endswith(domain):
            checks.append(_check("from", "From domain", "warn", f"@{domain} is a personal mailbox: fine for a few "
                                 "emails, but its daily limits are low and it is not meant for campaigns.",
                                 fix="Send from an address on your own domain."))
        else:
            checks.append(_check("from", "From domain", "fail", f"Sending as @{domain} through {smtp_host or 'another server'} "
                                 f"fails {domain}'s DMARC policy: most receivers reject or junk these emails.",
                                 fix="Send from an address on your own domain, set up with SPF, DKIM and DMARC."))
    with ThreadPoolExecutor(max_workers=4) as pool:
        spf = pool.submit(_spf_check, domain, resolver, provider)
        dkim = pool.submit(_dkim_check, domain, resolver, provider, dkim_selectors)
        dmarc = pool.submit(_dmarc_check, domain, resolver)
        mx = pool.submit(_mx_check, domain, resolver)
        checks += [spf.result(), dkim.result(), dmarc.result(), mx.result()]
    by_id = {c["id"]: c for c in checks}
    ok = lambda c: None if c["status"] == "unknown" else c["status"] in {"pass", "warn"}  # noqa: E731
    requirements = [
        dict(label="SPF record", met=ok(by_id["spf"])),
        dict(label="DKIM signing", met=ok(by_id["dkim"])),
        dict(label="DMARC record (p=none or stricter)", met=ok(by_id["dmarc"])),
        dict(label="From address on your own domain", met=not free),
        dict(label="One-click unsubscribe (RFC 8058)", met=one_click_unsubscribe),
        dict(label="SPF or DKIM aligned with the From domain", met=None,
             hint="Send a test to a Gmail address, open it and choose Show original: SPF, DKIM and DMARC should all say PASS."),
        dict(label="Spam complaints under 0.3%", met=None,
             hint="Watch it in Google Postmaster Tools and Microsoft SNDS once you send regularly."),
    ]
    weights = {"pass": 1.0, "warn": 0.6, "unknown": 0.4, "fail": 0.0}
    score = round(100 * sum(weights[c["status"]] for c in checks) / len(checks))
    return dict(domain=domain, provider=provider[0] if provider else "", free_mailbox=free, checks=checks,
                requirements=requirements, score=score)


# --------------------------------------------------------------------------- list hygiene
def domain_mail_status(domain: str, resolver: Resolver) -> str:
    """ok | a-only (no MX, mail goes to the A record) | null-mx | nxdomain | no-mail | error."""
    mx = resolver.query(domain, "MX")
    if mx.status == "nxdomain":
        return "nxdomain"
    if mx.status == "error":
        return "error"
    hosts = [r.split()[-1].rstrip(".") for r in mx.records if r.split()]
    if hosts:
        return "null-mx" if all(h in {"", "."} for h in hosts) or hosts == [""] else "ok"
    a = resolver.query(domain, "A")
    if a.status == "error":
        return "error"
    return "a-only" if a.records else "no-mail"


def suggest_domain(domain: str) -> str:
    if domain in DOMAIN_TYPOS:
        return DOMAIN_TYPOS[domain]
    head, _, tld = domain.rpartition(".")
    if head and tld in _TLD_TYPOS:
        return f"{head}.{_TLD_TYPOS[tld]}"
    return ""


_DOMAIN_REASONS = {
    "nxdomain": ("undeliverable", "The domain does not exist."),
    "null-mx": ("undeliverable", "The domain says it accepts no email."),
    "no-mail": ("undeliverable", "The domain has no mail server."),
    "a-only": ("risky", "The domain has no MX record; delivery may fail."),
    "error": ("unknown", "The domain could not be checked right now."),
    "skipped": ("unknown", "Not checked: time limit reached. Run the check again."),
}
_RANK = {"ok": 0, "unknown": 1, "risky": 2, "undeliverable": 3}


def check_addresses(emails: Iterable[str], resolver: Resolver | None = None, *, max_domains: int = 200,
                    workers: int = 12, time_budget: float = 25.0) -> list[dict[str, Any]]:
    """One verdict per address: ok, risky, undeliverable or unknown, with the reasons."""
    resolver = resolver or default_resolver()
    items = []
    for raw in emails:
        address = str(raw or "").strip()
        local, _, domain_part = address.rpartition("@")
        items.append((address, local.lower(), normalize_domain(domain_part)))
    domains = sorted({d for _, _, d in items if d and d not in FREE_MAILBOX_DOMAINS and d not in DISPOSABLE_DOMAINS})
    status: dict[str, str] = {d: "ok" for d in FREE_MAILBOX_DOMAINS}
    to_check = domains[:max_domains]
    status.update({d: "skipped" for d in domains[max_domains:]})
    if to_check:
        pool = ThreadPoolExecutor(max_workers=max(1, min(workers, len(to_check))))
        futures = {pool.submit(domain_mail_status, d, resolver): d for d in to_check}
        try:
            for future in as_completed(futures, timeout=time_budget):
                status[futures[future]] = future.result()
        except FutureTimeout:
            pass
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        for d in to_check:
            status.setdefault(d, "skipped")

    results = []
    for address, local, domain in items:
        verdict, reasons, suggestion = "ok", [], ""
        if not domain or not local:
            results.append(dict(email=address, verdict="undeliverable", reasons=["Not a valid address."], suggestion=""))
            continue

        def flag(level: str, reason: str) -> None:
            nonlocal verdict
            reasons.append(reason)
            if _RANK[level] > _RANK[verdict]:
                verdict = level

        base_local = local.split("+", 1)[0]
        if base_local in UNREADABLE_LOCAL_PARTS:
            flag("undeliverable", f"{base_local}@ addresses are not read by a person.")
        elif base_local in ROLE_LOCAL_PARTS:
            flag("risky", f"Role address ({base_local}@): shared inboxes report cold email as spam more often.")
        typo = suggest_domain(domain)
        if typo:
            suggestion = f"{address.rpartition('@')[0]}@{typo}"
            flag("risky", f"Looks like a typo of {typo}.")
        if domain in DISPOSABLE_DOMAINS:
            flag("risky", "Disposable address: it stops working within hours or days.")
        domain_state = status.get(domain, "ok")
        if domain_state in _DOMAIN_REASONS:
            level, reason = _DOMAIN_REASONS[domain_state]
            flag(level, reason)
        results.append(dict(email=address, verdict=verdict, reasons=reasons, suggestion=suggestion))
    return results


# --------------------------------------------------------------------------- content
SPAM_PHRASES = (
    "100% free", "act now", "apply now", "as seen on", "being a member", "best price", "buy direct", "buy now",
    "cash bonus", "click below", "click here", "congratulations", "dear friend", "double your", "earn money",
    "eliminate debt", "extra income", "free gift", "free money", "free trial", "get paid", "guaranteed",
    "increase sales", "limited time", "lowest price", "make money", "million dollars", "no catch", "no cost",
    "no credit check", "no obligation", "no risk", "once in a lifetime", "order now", "risk-free", "risk free",
    "special promotion", "this isn't spam", "this is not spam", "urgent", "winner", "you have been selected",
    "you've been selected", "100% satisfied", "$$$", "€€€",
    "gratuit", "félicitations", "argent facile", "gratis", "felicidades", "dinero fácil", "kostenlos",
    "gewinner", "dringend", "garantiert",
)
URL_SHORTENERS = {"bit.ly", "tinyurl.com", "t.co", "goo.gl", "ow.ly", "is.gd", "buff.ly", "rebrand.ly", "cutt.ly",
                  "shorturl.at", "rb.gy", "tiny.cc", "bl.ink", "t.ly", "s.id", "lnkd.in"}
GMAIL_CLIP_BYTES = 102 * 1024


class _HtmlScan(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[dict[str, str]] = []
        self.images: list[dict[str, str]] = []
        self.text: list[str] = []
        self.tags: set[str] = set()
        self._skip = 0
        self._link: dict[str, str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k: v or "" for k, v in attrs}
        self.tags.add(tag)
        if tag in {"style", "script", "head", "title"}:
            self._skip += 1
        elif tag == "a":
            self._link = {"href": a.get("href", "").strip(), "text": ""}
            self.links.append(self._link)
        elif tag == "img":
            self.images.append({"src": a.get("src", ""), "alt": a.get("alt", "")})

    def handle_endtag(self, tag: str) -> None:
        if tag in {"style", "script", "head", "title"} and self._skip:
            self._skip -= 1
        elif tag == "a":
            self._link = None

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        self.text.append(data)
        if self._link is not None:
            self._link["text"] += data


def _host(url: str) -> str:
    try:
        return (urllib.parse.urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def _same_site(a: str, b: str) -> bool:
    return bool(a and b) and organizational_domain(a) == organizational_domain(b)


def content_report(subject: str, preheader: str, html: str, text: str, *, unsubscribe_url: str = "",
                   sender_address: str = "") -> dict[str, Any]:
    issues: list[dict[str, str]] = []

    def add(level: str, message: str) -> None:
        issues.append(dict(level=level, message=message))

    subject = subject or ""
    if not subject.strip():
        add("error", "The subject is empty.")
    if len(subject) > 78:
        add("warn", f"The subject is {len(subject)} characters; phones show about 40–60.")
    elif len(subject) > 60:
        add("info", f"The subject is {len(subject)} characters; phones may cut it after about 60.")
    if re.match(r"^\s*(re|fw|fwd|tr|wg|rv)\s*:", subject, re.I):
        add("error", "The subject starts with RE: or FW: although this is not a reply: misleading subjects are "
                     "penalized by filters and illegal under CAN-SPAM.")
    caps = [w for w in re.findall(r"[^\W\d_]{4,}", subject) if w.isupper()]
    if len(caps) >= 2:
        add("warn", f"Words in capitals in the subject ({', '.join(caps[:3])}) read as shouting.")
    if subject.count("!") >= 2 or "?!" in subject or "!?" in subject:
        add("warn", "Several exclamation marks in the subject.")
    if not (preheader or "").strip():
        add("info", "No preview text (preheader): the inbox shows the first words of the email instead.")

    scan = _HtmlScan()
    try:
        scan.feed(html or "")
        scan.close()
    except Exception:  # noqa: BLE001 - a broken document is reported, not fatal
        add("warn", "The HTML could not be fully read; check it in the Code tab.")
    visible = re.sub(r"\s+", " ", " ".join(scan.text)).strip()

    haystack = f"{subject}\n{visible}\n{text or ''}".lower()
    found = [p for p in SPAM_PHRASES if p in haystack]
    in_subject = [p for p in found if p in subject.lower()]
    if in_subject:
        add("warn", f"The subject uses words filters associate with spam: {', '.join(in_subject[:4])}.")
    rest = [p for p in found if p not in in_subject]
    if len(rest) >= 3:
        add("warn", f"The text uses several words filters associate with spam: {', '.join(rest[:5])}.")
    elif rest:
        add("info", f"Words filters may associate with spam: {', '.join(rest)}.")

    web_links = [l for l in scan.links if l["href"].lower().startswith(("http://", "https://"))]
    unique = {l["href"] for l in web_links}
    if len(unique) > 15:
        add("warn", f"{len(unique)} different links: many links look like a newsletter or an ad.")
    hosts = {_host(l["href"]) for l in web_links}
    short = sorted(h for h in hosts if h in URL_SHORTENERS)
    if short:
        add("warn", f"Link shorteners ({', '.join(short)}) share their reputation with spammers; link to your own site.")
    if any(l["href"].lower().startswith("http://") for l in web_links):
        add("warn", "Some links use http:// instead of https://.")
    if any(re.match(r"^\d{1,3}(\.\d{1,3}){3}$", h or "") for h in hosts):
        add("error", "A link points to an IP address instead of a domain name: a classic phishing sign.")
    if any(l["href"].lower().startswith("javascript:") for l in scan.links):
        add("error", "A javascript: link: email clients block it and filters penalize it.")
    for link in web_links:
        shown = link["text"].strip().lower()
        shown_host = _host(shown if "://" in shown else f"https://{shown}") if re.match(
            r"^(https?://)?[a-z0-9.-]+\.[a-z]{2,}(/\S*)?$", shown) else ""
        if shown_host and not _same_site(shown_host, _host(link["href"])):
            add("error", f"A link shows {shown_host} but goes to {_host(link['href'])}: this looks like phishing.")
            break

    images = scan.images
    if images:
        no_alt = sum(1 for i in images if not i["alt"].strip())
        if no_alt:
            add("info", f"{no_alt} image(s) without alt text: shown as empty boxes when images are blocked.")
        if len(visible) < 150 * len(images):
            add("warn", "Mostly images and little text: filters cannot read images, and many inboxes hide them.")
    if any(i["src"].lower().startswith("http://") for i in images):
        add("info", "Some images load over http://; use https://.")

    if {"script", "iframe", "embed", "object"} & scan.tags:
        add("error", "The HTML contains script, iframe or embedded objects: email clients strip them and filters "
                     "penalize them.")
    if "form" in scan.tags:
        add("warn", "Forms inside emails are blocked by most clients; link to a page instead.")

    size = len((html or "").encode("utf-8"))
    if size > GMAIL_CLIP_BYTES:
        add("error", f"The HTML is {size // 1024} KB: Gmail cuts emails over 102 KB, hiding the end, including the "
                     "unsubscribe link.")
    elif size > 80 * 1024:
        add("info", f"The HTML is {size // 1024} KB, close to Gmail's 102 KB clipping limit.")
    if len((text or "").strip()) < 40:
        add("warn", "The plain-text part is nearly empty; some filters score that as spam.")

    if unsubscribe_url:
        if unsubscribe_url not in (html or "") and html_lib.escape(unsubscribe_url) not in (html or ""):
            add("error", "No unsubscribe link in the email body. Add {{ unsubscribe_url }} to the footer.")
    else:
        add("warn", "No unsubscribe address is set up, so the email has no way to opt out.")
    if not sender_address.strip():
        add("warn", "No postal address: anti-spam laws (CAN-SPAM, CASL, many EU laws) require one. Add it in Sender settings.")
    elif sender_address not in (text or "") and html_lib.escape(sender_address) not in (html or ""):
        add("warn", "The postal address from Sender settings does not appear in this email.")

    penalty = {"error": 25, "warn": 8, "info": 2}
    score = max(0, 100 - sum(penalty[i["level"]] for i in issues))
    order = {"error": 0, "warn": 1, "info": 2}
    issues.sort(key=lambda i: order[i["level"]])
    return dict(score=score, issues=issues, size_kb=round(size / 1024, 1), links=len(unique), images=len(images))


# --------------------------------------------------------------------------- bounces
_ENHANCED = re.compile(r"\b([245])\.(\d{1,3})\.(\d{1,3})\b")
_HARD_WORDS = ("user unknown", "unknown user", "no such user", "does not exist", "doesn't exist", "not exist",
               "invalid recipient", "recipient not found", "unknown recipient", "no mailbox", "mailbox not found",
               "mailbox unavailable", "account disabled", "account has been disabled", "address rejected",
               "unrouteable", "no such recipient", "recipient address rejected", "user not found", "inactive")
_BLOCK_WORDS = ("spam", "blocked", "blacklist", "blocklist", "block list", "reputation", "spamhaus", "policy",
                "rejected due to", "not authorized", "dmarc", "authentication", "unsolicited", "abuse", "rbl",
                "content rejected", "message rejected")


def classify_bounce(code: int, message: str) -> str:
    """hard (bad address) | soft (temporary, or mailbox full) | block (the message or sender was refused) | ""."""
    text = (message or "").lower()
    enhanced = _ENHANCED.search(text)
    klass, subject, detail = (int(g) for g in enhanced.groups()) if enhanced else (0, 0, 0)
    if 400 <= code < 500 or klass == 4:
        return "soft"
    if not 500 <= code < 600:
        return ""
    if code == 552 or (subject, detail) == (2, 2):
        return "soft"  # mailbox full
    if subject == 1 or (subject, detail) in {(4, 1), (4, 4), (2, 1)}:
        return "hard"
    if subject == 7:
        return "block"
    if any(w in text for w in _HARD_WORDS):
        return "hard"
    if any(w in text for w in _BLOCK_WORDS):
        return "block"
    return "hard" if code in {550, 551, 553} else ""
