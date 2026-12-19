"""The web API end to end, with a fake SMTP server and a fake unsubscribe store."""
import io
import smtplib
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from polymail.sender import unsubscribe_token
from polymail.web import create_app

ROOT = Path(__file__).resolve().parent.parent
SAMPLES = ROOT / "samples"
H = {"X-Polymail": "1"}
HTTPS = "https://localhost"
ENV = {
    "APP_PASSWORD": "correct horse", "SECRET_KEY": "k" * 32, "UNSUBSCRIBE_SECRET": "u" * 32,
    "SMTP_HOST": "smtp.test", "SMTP_PORT": "587", "SMTP_SECURITY": "none", "SMTP_USERNAME": "user",
    "SMTP_PASSWORD": "smtp-secret-value", "FROM_EMAIL": "sam@us.example", "FROM_NAME": "Sam Seller",
    "SENDER_ADDRESS": "1 Road, Town", "SENDER_COMPANY": "Us Inc", "RATE_PER_MINUTE": "0",
    "PUBLIC_BASE_URL": "https://mail.us.example",
}


class FakeSMTP:
    sent: list = []
    login_error: Exception | None = None

    def __init__(self, host, port, timeout=None):
        pass

    def ehlo(self):
        pass

    def starttls(self, context=None):
        pass

    def login(self, user, password):
        if FakeSMTP.login_error:
            raise FakeSMTP.login_error

    def send_message(self, msg):
        FakeSMTP.sent.append(msg)

    def quit(self):
        pass


class FakeKV:
    def __init__(self, emails=()):
        self.emails = {e.lower() for e in emails}

    def add(self, email):
        self.emails.add(email.lower())

    def members(self):
        return set(self.emails)

    def which_suppressed(self, emails):
        return {e.lower() for e in emails if e.lower() in self.emails}


@pytest.fixture(autouse=True)
def reset():
    FakeSMTP.sent, FakeSMTP.login_error = [], None


def make_client(env=None, kv=None, clock=None):
    waits = []
    kwargs = dict(smtp_factory=FakeSMTP, kv=kv, sleep=waits.append)
    if clock:
        kwargs["clock"] = clock
    client = create_app({**ENV, **(env or {})}, **kwargs).test_client()
    client.waits = waits
    return client


def login(client, password="correct horse"):
    return client.post("/api/login", json={"password": password}, headers=H, base_url=HTTPS)


@pytest.fixture
def client():
    c = make_client()
    assert login(c).status_code == 200
    return c


def inspect(client, *names):
    data = {"files": [(io.BytesIO((SAMPLES / n).read_bytes()), n) for n in names]}
    return client.post("/api/inspect", data=data, headers=H, content_type="multipart/form-data", base_url=HTTPS)


def post(client, path, payload):
    return client.post(path, json=payload, headers=H, base_url=HTTPS)


# ------------------------------------------------------------------ access
def test_api_needs_sign_in_and_header():
    c = make_client()
    assert c.get("/api/config", headers=H, base_url=HTTPS).status_code == 401
    assert c.get("/api/config", base_url=HTTPS).status_code == 403  # no X-Polymail header


def test_wrong_password_is_slowed_down_and_refused():
    c = make_client()
    assert login(c, "nope").status_code == 401
    assert c.waits == [1.0]


def test_session_cookie_is_locked_down():
    cookie = login(make_client()).headers["Set-Cookie"]
    assert "HttpOnly" in cookie and "Secure" in cookie and "SameSite=Lax" in cookie


def test_config_never_returns_the_smtp_password(client):
    r = client.get("/api/config", headers=H, base_url=HTTPS)
    assert r.status_code == 200
    assert "smtp-secret-value" not in r.get_data(as_text=True)
    assert r.json["smtp"]["password_set"] is True


def test_site_without_app_password_cannot_be_signed_into():
    c = make_client({"APP_PASSWORD": ""})
    assert c.get("/api/session", headers=H, base_url=HTTPS).json == {"authenticated": False, "configured": False}
    assert login(c, "").status_code == 503


def test_changing_app_password_signs_everyone_out(client):
    cookie = client.get_cookie("polymail_session")
    other = make_client({"APP_PASSWORD": "new password"})
    other.set_cookie("polymail_session", cookie.value, domain=cookie.domain)
    assert other.get("/api/config", headers=H, base_url=HTTPS).status_code == 401


def test_page_and_security_headers(client):
    r = client.get("/", base_url=HTTPS)
    assert r.status_code == 200 and b"Polymail" in r.data
    assert "script-src 'self'" in r.headers["Content-Security-Policy"]
    assert r.headers["X-Frame-Options"] == "DENY"


# ------------------------------------------------------------------ import and preview
def test_inspect_merges_files_and_plans_languages(client):
    r = inspect(client, "contacts.csv", "contacts.xml")
    assert r.status_code == 200, r.json
    assert len(r.json["contacts"]) == 12
    assert r.json["plan"] == {"en": 4, "fr": 3, "es": 2, "de": 1, "pt-BR": 1, "ar": 1}
    assert len(r.json["rejected"]) == 4  # two bad rows in each file


@pytest.mark.parametrize("name", ["contacts.xlsx", "contacts.ods", "contacts.json", "contacts.vcf"])
def test_inspect_every_sample_format(client, name):
    r = inspect(client, name)
    assert r.status_code == 200, r.json
    assert r.json["contacts"]


def test_inspect_refuses_xml_entities(client):
    bomb = b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "aaaa"><!ENTITY b "&a;&a;&a;">]><c><e>&b;</e></c>'
    data = {"files": [(io.BytesIO(bomb), "bomb.xml")]}
    r = client.post("/api/inspect", data=data, headers=H, content_type="multipart/form-data", base_url=HTTPS)
    assert r.status_code == 400 and "not accepted" in r.json["error"]


def test_preview_arabic_is_right_to_left(client):
    contact = {"email": "omar@example.sa", "first_name": "Omar", "company": "Najm"}
    r = post(client, "/api/preview", {"language": "ar", "contact": contact})
    assert r.status_code == 200, r.json
    assert r.json["direction"] == "rtl" and 'dir="rtl"' in r.json["html"]
    assert "Najm" in r.json["subject"]


def test_template_edited_in_browser_runs_sandboxed(client):
    evil = "translations:\n  en:\n    subject: \"{{ ''.__class__.__mro__[1].__subclasses__() }}\"\n"
    r = post(client, "/api/preview", {"template": {"yaml": evil, "html": "<p>{{ t.subject }}</p>"}})
    assert r.status_code == 400 and "not allowed" in r.json["error"]


def test_template_check_reports_problems(client):
    yaml_text = "default_language: en\ntranslations:\n  en: {subject: Hi, body: Text}\n  fr: {subject: Salut}\n"
    r = post(client, "/api/template/check", {"template": {"yaml": yaml_text, "html": "<p>{{ t.body }}</p>"}})
    assert r.status_code == 200
    assert r.json["languages"] == ["en", "fr"]
    assert any("fr" in p and "body" in p for p in r.json["problems"])


# ------------------------------------------------------------------ sending
CONTACTS = [
    {"email": "ana@example.es", "first_name": "Ana", "language": "es"},
    {"email": "omar@example.sa", "first_name": "Omar", "language": "ar"},
    {"email": "gone@example.com", "first_name": "Gone", "language": "en"},
    {"email": "not-an-address", "first_name": "Bad"},
]


def test_dry_run_builds_everything_and_sends_nothing(client):
    r = post(client, "/api/send", {"campaign": "c1", "dry_run": True, "contacts": CONTACTS})
    assert r.status_code == 200, r.json
    assert [row["status"] for row in r.json["results"]] == ["dry-run", "dry-run", "dry-run", "failed"]
    assert r.json["processed"] == 4 and FakeSMTP.sent == []


def test_real_send_skips_unsubscribed_and_signs_unsubscribe_links():
    kv = FakeKV(["GONE@example.com"])
    c = make_client(kv=kv)
    login(c)
    r = post(c, "/api/send", {"campaign": "c1", "contacts": CONTACTS})
    rows = {row["email"]: row for row in r.json["results"]}
    assert rows["ana@example.es"]["status"] == "sent" and rows["ana@example.es"]["language"] == "es"
    assert rows["omar@example.sa"]["language"] == "ar"
    assert rows["gone@example.com"]["status"] == "skipped-suppressed"
    assert rows["not-an-address"]["status"] == "failed"
    assert [m["To"] for m in FakeSMTP.sent] == ["Ana <ana@example.es>", "Omar <omar@example.sa>"]

    msg = FakeSMTP.sent[0]
    assert msg["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    link = msg["List-Unsubscribe"].strip("<>")
    assert link.startswith("https://mail.us.example/unsubscribe?")

    # The link works: GET shows a confirmation, POST (one-click) records the address.
    url = urlparse(link)
    assert parse_qs(url.query)["lang"] == ["es"]
    path = f"{url.path}?{url.query}"
    page = c.get(path, base_url=HTTPS)
    assert page.status_code == 200 and b"<b>ana@example.es</b>" in page.data and b"<form" in page.data
    assert c.post(path, data={"List-Unsubscribe": "One-Click"}, base_url=HTTPS).status_code == 200
    assert "ana@example.es" in kv.emails


def test_unsubscribe_with_a_forged_token_is_refused():
    kv = FakeKV()
    r = make_client(kv=kv).post("/unsubscribe?email=victim@example.com&token=0000", base_url=HTTPS)
    assert r.status_code == 400 and kv.emails == set()


def test_unsubscribe_without_kv_emails_the_owner():
    token = unsubscribe_token("ana@example.es", ENV["UNSUBSCRIBE_SECRET"])
    r = make_client().post(f"/unsubscribe?email=ana@example.es&token={token}&lang=fr", base_url=HTTPS)
    assert r.status_code == 200 and b"ana@example.es" in r.data and b'lang="fr"' in r.data
    assert FakeSMTP.sent[-1]["Subject"] == "Unsubscribe: ana@example.es"
    assert FakeSMTP.sent[-1]["To"] == "sam@us.example"


def test_bad_smtp_login_stops_without_losing_the_contact():
    FakeSMTP.login_error = smtplib.SMTPAuthenticationError(535, b"bad credentials")
    c = make_client()
    login(c)
    r = post(c, "/api/send", {"campaign": "c1", "contacts": CONTACTS[:2]})
    assert r.status_code == 200
    assert "login refused" in r.json["stopped"]
    assert r.json["processed"] == 0 and r.json["results"] == []  # the browser keeps both for the next try


def test_batch_stops_at_the_time_budget():
    ticks = iter(range(0, 100_000, 30))  # every clock() call moves 30 s on
    c = make_client({"MAX_DURATION": "60"}, clock=lambda: next(ticks))
    login(c)
    r = post(c, "/api/send", {"campaign": "c1", "contacts": CONTACTS[:2]})
    assert r.json["processed"] == 1  # the second contact waits for the next request


def test_header_injection_through_a_name_is_neutralised(client):
    contact = {"email": "ana@example.es", "first_name": "Ana\r\nBcc: spy@evil.example", "language": "es"}
    r = post(client, "/api/send", {"campaign": "c1", "contacts": [contact]})
    assert r.json["results"][0]["status"] == "sent"
    msg = FakeSMTP.sent[0]
    assert msg["Bcc"] is None
    assert b"\r\nBcc:" not in msg.as_bytes()


def test_send_needs_a_campaign_name(client):
    assert post(client, "/api/send", {"campaign": " ", "contacts": CONTACTS}).status_code == 400


def test_test_email_goes_only_to_the_given_address(client):
    r = post(client, "/api/test", {"to": "me@us.example", "language": "fr",
                                   "contact": {"email": "ana@example.es", "first_name": "Ana"}})
    assert r.status_code == 200, r.json
    assert [m["To"] for m in FakeSMTP.sent] == ["Ana <me@us.example>"]
    assert FakeSMTP.sent[0]["Subject"].startswith("[TEST] ")
