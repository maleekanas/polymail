import csv
import email
import smtplib
from pathlib import Path

import pytest

from polymail.importers import Contact
from polymail.render import EmailTemplate
from polymail.sender import (
    OutboxTransport,
    Settings,
    SmtpSettings,
    SmtpTransport,
    load_settings,
    run_campaign,
    unsubscribe_link,
)

ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = EmailTemplate(ROOT / "templates" / "prospect_intro")

CONTACTS = [
    Contact(email="ana@example.es", first_name="Ana", company="Ventas", language="es-MX"),
    Contact(email="omar@example.sa", first_name="Omar", company="Najm", language="Arabic"),
    Contact(email="emily@example.com", first_name="Emily", language=""),
    Contact(email="gone@example.com", first_name="Gone", language="en"),
]


@pytest.fixture
def settings(tmp_path):
    (tmp_path / "suppress.txt").write_text("GONE@example.com\n", encoding="utf-8")
    return Settings(
        smtp=SmtpSettings(host="smtp.test", port=587, security="none", username="u", password="p"),
        from_email="sam@us.example", from_name="Sam Seller", campaign_id="t1", rate_per_minute=0,
        max_retries=2, unsubscribe_url="https://us.example/u?e={email}&t={token}", unsubscribe_mailto="u@us.example",
        unsubscribe_secret="s3cret", suppression_file=str(tmp_path / "suppress.txt"),
        log_file=str(tmp_path / "log.csv"), outbox_dir=str(tmp_path / "outbox"),
        template_vars={"from_name": "Sam Seller", "sender_company": "Us", "sender_address": "1 Road"},
    )


class FakeSMTP:
    """Stands in for smtplib.SMTP. `script` maps an address to the errors to raise, one per attempt."""

    instances: list["FakeSMTP"] = []
    script: dict[str, list[Exception]] = {}
    login_error: Exception | None = None

    def __init__(self, host, port, timeout=None):
        self.sent: list = []
        FakeSMTP.instances.append(self)

    def ehlo(self):
        pass

    def starttls(self, context=None):
        pass

    def login(self, user, password):
        if FakeSMTP.login_error:
            raise FakeSMTP.login_error

    def send_message(self, msg):
        to = msg["To"].split("<")[-1].rstrip(">")
        errors = FakeSMTP.script.get(to)
        if errors:
            raise errors.pop(0)
        self.sent.append(msg)

    def quit(self):
        pass


@pytest.fixture(autouse=True)
def reset_fake():
    FakeSMTP.instances, FakeSMTP.script, FakeSMTP.login_error = [], {}, None


def sent_messages():
    return [m for conn in FakeSMTP.instances for m in conn.sent]


def read_log(settings):
    with open(settings.log_file, newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def smtp(settings):
    return SmtpTransport(settings.smtp, FakeSMTP)


def test_each_contact_gets_its_language_and_suppressed_are_skipped(settings):
    summary = run_campaign(CONTACTS, TEMPLATE, settings, smtp(settings), sleep=lambda s: None)
    assert summary.counts["sent"] == 3 and summary.counts["skipped: suppressed"] == 1
    langs = {m["To"].split("<")[-1].rstrip(">"): m["Content-Language"] for m in sent_messages()}
    assert langs == {"ana@example.es": "es", "omar@example.sa": "ar", "emily@example.com": "en"}


def test_message_has_both_parts_and_unsubscribe_headers(settings):
    run_campaign(CONTACTS[:1], TEMPLATE, settings, smtp(settings), sleep=lambda s: None)
    [msg] = sent_messages()
    parsed = email.message_from_bytes(msg.as_bytes())
    assert parsed.get_content_type() == "multipart/alternative"
    assert [p.get_content_type() for p in parsed.get_payload()] == ["text/plain", "text/html"]
    assert "mailto:u@us.example" in msg["List-Unsubscribe"]
    assert "https://us.example/u?e=ana%40example.es" in msg["List-Unsubscribe"]
    assert msg["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    assert msg["Subject"] == "Una idea rápida para Ventas"


def test_rerun_resumes_without_duplicates(settings):
    run_campaign(CONTACTS, TEMPLATE, settings, smtp(settings), sleep=lambda s: None)
    second = run_campaign(CONTACTS, TEMPLATE, settings, smtp(settings), sleep=lambda s: None)
    assert second.counts["sent"] == 0 and second.counts["skipped: sent before"] == 3
    assert len(sent_messages()) == 3


def test_temporary_failure_is_retried_permanent_is_skipped(settings):
    FakeSMTP.script = {
        "ana@example.es": [smtplib.SMTPRecipientsRefused({"ana@example.es": (451, b"try later")})],
        "omar@example.sa": [smtplib.SMTPRecipientsRefused({"omar@example.sa": (550, b"no such user")})],
        "emily@example.com": [smtplib.SMTPServerDisconnected("dropped")],
    }
    summary = run_campaign(CONTACTS, TEMPLATE, settings, smtp(settings), sleep=lambda s: None)
    assert summary.counts["sent"] == 2 and summary.counts["bounced"] == 1
    rows = {r["email"]: r for r in read_log(settings) if r["status"] != "skipped-suppressed"}
    assert rows["ana@example.es"]["attempts"] == "2"
    omar = rows["omar@example.sa"]
    assert omar["status"] == "bounced" and omar["bounce"] == "hard" and "550" in omar["error"]
    assert "omar@example.sa" in Path(settings.suppression_file).read_text(encoding="utf-8").lower()
    assert rows["emily@example.com"]["status"] == "sent"  # reconnected after the drop
    assert len(FakeSMTP.instances) == 2


def test_bad_login_stops_the_run(settings):
    FakeSMTP.login_error = smtplib.SMTPAuthenticationError(535, b"bad credentials")
    summary = run_campaign(CONTACTS, TEMPLATE, settings, smtp(settings), sleep=lambda s: None)
    assert "login refused" in summary.stopped_reason
    assert summary.counts["sent"] == 0


def test_throttle_spaces_sends(settings):
    settings.rate_per_minute = 30  # one every 2 seconds
    waits = []
    run_campaign(CONTACTS, TEMPLATE, settings, smtp(settings), sleep=waits.append, clock=lambda: 100.0)
    assert waits == [2.0, 2.0]


def test_dry_run_writes_eml_and_does_not_count_as_sent(settings):
    summary = run_campaign(CONTACTS, TEMPLATE, settings, OutboxTransport(settings.outbox_dir))
    files = sorted(p.name for p in Path(settings.outbox_dir).iterdir())
    assert summary.counts["dry-run"] == 3 and len(files) == 3
    assert files[1].startswith("00002_ar_")
    real = run_campaign(CONTACTS, TEMPLATE, settings, smtp(settings), sleep=lambda s: None)
    assert real.counts["sent"] == 3  # a dry run never blocks the real send


def test_unsubscribe_link_is_encoded_and_signed(settings):
    link = unsubscribe_link(settings, "a+b@example.com", "fr")
    assert link.startswith("https://us.example/u?e=a%2Bb%40example.com&t=")
    token = link.split("t=")[1]
    assert len(token) == 32
    assert unsubscribe_link(settings, "A+B@example.com", "fr").endswith(token)  # case-insensitive


def test_load_settings_reads_password_from_dotenv(tmp_path, monkeypatch):
    monkeypatch.delenv("SMTP_PASSWORD", raising=False)
    (tmp_path / ".env").write_text("SMTP_PASSWORD=from-dotenv\n", encoding="utf-8")
    (tmp_path / "config.yaml").write_text(
        "smtp: {host: h, port: 465, security: ssl, username: u}\n"
        "sender: {from_email: me@x.example, from_name: Me, sender_company: Co}\n"
        "campaign: {id: c1}\n", encoding="utf-8")
    settings = load_settings(tmp_path / "config.yaml")
    assert settings.smtp.password == "from-dotenv"
    assert settings.template_vars["sender_company"] == "Co"
    assert settings.campaign_id == "c1"
