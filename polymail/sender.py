"""Send one rendered email per contact, safely and resumably.

* Dry run writes every message as an .eml file you can open in a mail client.
* Each result is appended to a CSV log right away, so a stopped run (Ctrl+C,
  crash, lost connection) picks up where it left off: addresses already marked
  ``sent`` for the same campaign are skipped.
* Addresses on the suppression list (unsubscribed, bounced) are never emailed.
* Sending is throttled to ``rate_per_minute``. Temporary failures (4xx, dropped
  connection) are retried with back-off; permanent ones (5xx) are logged and
  skipped. A rejected login or sender address stops the run.
* Every message has List-Unsubscribe headers and a plain-text part.

The command line uses :func:`run_campaign`. The web version calls
:func:`prepare_message` and :func:`deliver` itself, one small batch per request.
"""
from __future__ import annotations

import csv
import hashlib
import hmac
import json
import os
import re
import smtplib
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping
from urllib.parse import quote

import yaml

from polymail.deliverability import classify_bounce
from polymail.importers import Contact, load_email_set
from polymail.language import LanguageChoice
from polymail.render import EmailTemplate, RenderedEmail, TemplateError

LOG_FIELDS = ["timestamp", "campaign", "email", "language", "language_reason", "status",
              "attempts", "message_id", "error", "source", "bounce"]


class ConfigError(Exception):
    pass


class FatalSendError(Exception):
    """Stops the whole run: bad login, sender refused, server unreachable."""

    def __init__(self, message: str, attempts: int | None = None):
        super().__init__(message)
        self.attempts = attempts  # set when a recipient's own attempt caused the stop


# --------------------------------------------------------------------------- settings
@dataclass
class SmtpSettings:
    host: str = "localhost"
    port: int = 587
    security: str = "starttls"  # starttls | ssl | none
    username: str = ""
    password: str = ""
    timeout: float = 30.0
    auth: str = "password"  # password | oauth2-microsoft (Microsoft 365, app-only OAuth: no password sign-in)
    oauth_tenant: str = ""
    oauth_client_id: str = ""
    oauth_client_secret: str = ""


@dataclass
class Settings:
    smtp: SmtpSettings
    from_email: str
    from_name: str = ""
    reply_to: str = ""
    campaign_id: str = "campaign"
    rate_per_minute: float = 30.0
    max_retries: int = 3
    unsubscribe_url: str = ""
    unsubscribe_mailto: str = ""
    unsubscribe_secret: str = ""
    suppression_file: str = ""
    log_file: str = "logs/{campaign}.csv"
    outbox_dir: str = "outbox/{campaign}"
    use_email_domain_for_language: bool = False
    template_vars: dict[str, Any] = field(default_factory=dict)
    # Reputation guards: stop when too many addresses bounce, or when servers keep refusing as spam.
    max_bounce_rate: float = 0.05
    bounce_min_sample: int = 20
    stop_after_blocks: int = 3
    auto_suppress_bounces: bool = True

    def path(self, pattern: str) -> Path:
        return Path(pattern.replace("{campaign}", _safe_name(self.campaign_id)))


def _safe_name(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", value).strip("-") or "campaign"


def load_dotenv(path: str | Path = ".env") -> None:
    """Minimal .env reader: KEY=value lines; real environment variables win."""
    path = Path(path)
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip("'\""))


def _expand_env(value: Any) -> Any:
    if isinstance(value, str):
        return re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", lambda m: os.environ.get(m.group(1), ""), value)
    if isinstance(value, dict):
        return {k: _expand_env(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand_env(v) for v in value]
    return value


def _security(value: Any) -> str:
    security = str(value or "starttls").lower()
    if security not in {"starttls", "ssl", "none"}:
        raise ConfigError("SMTP security must be starttls, ssl or none.")
    return security


AUTH_METHODS = ("password", "oauth2-microsoft")
_TENANT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,252}$")


def _auth(value: Any) -> str:
    auth = str(value or "password").lower()
    if auth not in AUTH_METHODS:
        raise ConfigError("SMTP_AUTH must be password or oauth2-microsoft.")
    return auth


def _check_oauth(smtp: "SmtpSettings") -> None:
    if smtp.auth != "oauth2-microsoft" or not smtp.host:
        return
    missing = [name for name, value in (("tenant ID", smtp.oauth_tenant), ("client ID", smtp.oauth_client_id),
                                        ("client secret", smtp.oauth_client_secret), ("mailbox (username)", smtp.username))
               if not value]
    if missing:
        raise ConfigError("Microsoft 365 OAuth needs " + ", ".join(missing) + ".")
    if not _TENANT.match(smtp.oauth_tenant):
        raise ConfigError("The Microsoft tenant ID must be a GUID or a domain such as contoso.onmicrosoft.com.")


def load_settings(path: str | Path, campaign_id: str | None = None) -> Settings:
    path = Path(path)
    if not path.is_file():
        raise ConfigError(f"Config file {path} not found. Copy config.example.yaml to {path.name} and fill it in.")
    load_dotenv(path.parent / ".env")
    raw = _expand_env(yaml.safe_load(path.read_text(encoding="utf-8")) or {})
    smtp_raw = raw.get("smtp") or {}
    sender = dict(raw.get("sender") or {})
    campaign = raw.get("campaign") or {}

    password = smtp_raw.get("password") or os.environ.get(smtp_raw.get("password_env") or "SMTP_PASSWORD", "")
    security = _security(smtp_raw.get("security", "starttls"))
    smtp = SmtpSettings(
        host=str(smtp_raw.get("host", "localhost")),
        port=int(smtp_raw.get("port", 465 if security == "ssl" else 587)),
        security=security,
        username=str(smtp_raw.get("username", "") or ""),
        password=password,
        timeout=float(smtp_raw.get("timeout", 30)),
        auth=_auth(smtp_raw.get("auth")),
        oauth_tenant=str(smtp_raw.get("tenant_id", "") or ""),
        oauth_client_id=str(smtp_raw.get("client_id", "") or ""),
        oauth_client_secret=str(smtp_raw.get("client_secret", "")
                                or os.environ.get(smtp_raw.get("client_secret_env") or "MS_CLIENT_SECRET", "")),
    )
    _check_oauth(smtp)
    from_email = str(sender.pop("from_email", "") or "")
    if not from_email or "@" not in from_email:
        raise ConfigError("sender.from_email is required.")
    from_name = str(sender.pop("from_name", "") or "")
    reply_to = str(sender.pop("reply_to", "") or "")
    return Settings(
        smtp=smtp,
        from_email=from_email,
        from_name=from_name,
        reply_to=reply_to,
        campaign_id=str(campaign_id or campaign.get("id") or "campaign"),
        rate_per_minute=float(campaign.get("rate_per_minute", 30)),
        max_retries=int(campaign.get("max_retries", 3)),
        unsubscribe_url=str(campaign.get("unsubscribe_url", "") or ""),
        unsubscribe_mailto=str(campaign.get("unsubscribe_mailto", "") or ""),
        unsubscribe_secret=os.environ.get(campaign.get("unsubscribe_secret_env") or "UNSUBSCRIBE_SECRET", ""),
        suppression_file=str(campaign.get("suppression_file", "") or ""),
        log_file=str(campaign.get("log_file", "logs/{campaign}.csv")),
        outbox_dir=str(campaign.get("outbox_dir", "outbox/{campaign}")),
        use_email_domain_for_language=bool(campaign.get("use_email_domain_for_language", False)),
        template_vars={"from_name": from_name, "from_email": from_email, **sender},
        max_bounce_rate=float(campaign.get("max_bounce_rate", 0.05)),
        bounce_min_sample=int(campaign.get("bounce_min_sample", 20)),
        stop_after_blocks=int(campaign.get("stop_after_blocks", 3)),
        auto_suppress_bounces=bool(campaign.get("auto_suppress_bounces", True)),
    )


def settings_from_env(env: Mapping[str, str] | None = None, campaign_id: str = "campaign") -> Settings:
    """Settings from environment variables (the web version: Vercel project settings).

    SMTP_HOST, SMTP_PORT, SMTP_SECURITY, SMTP_USERNAME, SMTP_PASSWORD, FROM_EMAIL,
    FROM_NAME, REPLY_TO, RATE_PER_MINUTE, MAX_RETRIES, UNSUBSCRIBE_MAILTO; every
    SENDER_* variable becomes a template variable (SENDER_PHONE -> sender_phone).
    """
    env = os.environ if env is None else env
    from_email = (env.get("FROM_EMAIL") or "").strip()
    if not from_email or "@" not in from_email:
        raise ConfigError("FROM_EMAIL is not set.")
    security = _security(env.get("SMTP_SECURITY"))
    try:
        port = int(env.get("SMTP_PORT") or (465 if security == "ssl" else 587))
        rate = float(env.get("RATE_PER_MINUTE") or 30)
        retries = int(env.get("MAX_RETRIES") or 3)
    except ValueError as exc:
        raise ConfigError(f"SMTP_PORT, RATE_PER_MINUTE and MAX_RETRIES must be numbers ({exc}).") from exc
    from_name = (env.get("FROM_NAME") or "").strip()
    sender_vars = {k.lower(): v for k, v in env.items() if k.startswith("SENDER_") and v}  # SENDER_PHONE -> sender_phone
    smtp = SmtpSettings(
        host=(env.get("SMTP_HOST") or "").strip(),
        port=port,
        security=security,
        username=(env.get("SMTP_USERNAME") or "").strip(),
        password=env.get("SMTP_PASSWORD") or "",
        timeout=float(env.get("SMTP_TIMEOUT") or 20),
        auth=_auth(env.get("SMTP_AUTH")),
        oauth_tenant=(env.get("MS_TENANT_ID") or "").strip(),
        oauth_client_id=(env.get("MS_CLIENT_ID") or "").strip(),
        oauth_client_secret=env.get("MS_CLIENT_SECRET") or "",
    )
    _check_oauth(smtp)
    return Settings(
        smtp=smtp,
        from_email=from_email,
        from_name=from_name,
        reply_to=(env.get("REPLY_TO") or "").strip(),
        campaign_id=campaign_id,
        rate_per_minute=rate,
        max_retries=retries,
        unsubscribe_mailto=(env.get("UNSUBSCRIBE_MAILTO") or "").strip(),
        template_vars={"from_name": from_name, "from_email": from_email, **sender_vars},
    )


# --------------------------------------------------------------------------- messages
def unsubscribe_token(email: str, secret: str) -> str:
    if not secret:
        return ""
    return hmac.new(secret.encode(), email.lower().encode(), hashlib.sha256).hexdigest()[:32]


def unsubscribe_link(settings: Settings, email: str, language: str) -> str:
    if not settings.unsubscribe_url:
        return f"mailto:{settings.unsubscribe_mailto}?subject=unsubscribe" if settings.unsubscribe_mailto else ""
    values = {"email": email, "token": unsubscribe_token(email, settings.unsubscribe_secret),
              "campaign": settings.campaign_id, "lang": language}
    return re.sub(r"\{(email|token|campaign|lang)\}", lambda m: quote(values[m.group(1)], safe=""),
                  settings.unsubscribe_url)


def build_context(contact: Contact, settings: Settings, language: str) -> dict[str, Any]:
    return {**settings.template_vars, **contact.template_vars(),
            "unsubscribe_url": unsubscribe_link(settings, contact.email, language),
            "campaign_id": settings.campaign_id}


def _header_text(value: str) -> str:
    """No line breaks in header values: a name like "Ana\\r\\nBcc: x" must not add a header."""
    return re.sub(r"[\r\n\t]+", " ", str(value or "")).strip()


def build_message(rendered: RenderedEmail, contact: Contact, settings: Settings, unsubscribe_url: str) -> EmailMessage:
    msg = EmailMessage()
    domain = settings.from_email.rsplit("@", 1)[-1]
    from_name, to_name = _header_text(settings.from_name), _header_text(contact.full_name)
    msg["From"] = formataddr((from_name, settings.from_email)) if from_name else settings.from_email
    msg["To"] = formataddr((to_name, contact.email)) if to_name else contact.email
    if settings.reply_to:
        msg["Reply-To"] = _header_text(settings.reply_to)
    msg["Subject"] = rendered.subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=domain)
    unsubscribe = []
    if settings.unsubscribe_mailto:
        unsubscribe.append(f"<mailto:{settings.unsubscribe_mailto}?subject=unsubscribe>")
    if unsubscribe_url.startswith("http"):
        unsubscribe.append(f"<{unsubscribe_url}>")
    if unsubscribe:
        msg["List-Unsubscribe"] = ", ".join(unsubscribe)
    if unsubscribe_url.startswith("https://"):
        msg["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
    msg["X-Campaign-ID"] = _header_text(settings.campaign_id)
    # Gmail's Feedback Loop groups spam complaints by these fields in Postmaster Tools.
    msg["Feedback-ID"] = f"{_safe_name(settings.campaign_id)[:60]}:polymail:{_safe_name(domain)[:60]}"
    msg.set_content(rendered.text, charset="utf-8")
    msg.add_alternative(rendered.html, subtype="html", charset="utf-8")
    # After set_content/add_alternative: they move or drop Content-* headers set earlier.
    msg["Content-Language"] = rendered.language
    return msg


@dataclass
class Prepared:
    choice: LanguageChoice
    rendered: RenderedEmail
    message: EmailMessage


def prepare_message(contact: Contact, template: EmailTemplate, settings: Settings,
                    choice: LanguageChoice | None = None) -> Prepared:
    """Pick the language, render the template and build the message. Raises TemplateError."""
    choice = choice or template.choose_language(contact.language, contact.country, contact.email)
    context = build_context(contact, settings, choice.language)
    rendered = template.render(context, choice)
    return Prepared(choice, rendered, build_message(rendered, contact, settings, context["unsubscribe_url"]))


# --------------------------------------------------------------------------- transports
MICROSOFT_TOKEN_URL = "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
MICROSOFT_SMTP_SCOPE = "https://outlook.office365.com/.default"


def fetch_microsoft_token(s: SmtpSettings, opener: Callable[..., Any] = urllib.request.urlopen) -> str:
    """An app-only access token for SMTP AUTH on Exchange Online (client credentials grant)."""
    url = MICROSOFT_TOKEN_URL.format(tenant=urllib.parse.quote(s.oauth_tenant, safe=""))
    data = urllib.parse.urlencode({"client_id": s.oauth_client_id, "client_secret": s.oauth_client_secret,
                                   "scope": MICROSOFT_SMTP_SCOPE, "grant_type": "client_credentials"}).encode()
    request = urllib.request.Request(url, data=data, method="POST",
                                     headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with opener(request, timeout=s.timeout) as resp:
            body = json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        try:
            detail = json.loads(exc.read().decode()).get("error_description", "")
        except Exception:  # noqa: BLE001
            detail = ""
        raise FatalSendError(f"Microsoft sign-in refused ({exc.code}): {detail.splitlines()[0] if detail else exc.reason}") from exc
    except (OSError, ValueError) as exc:
        raise FatalSendError(f"Cannot reach Microsoft sign-in: {exc}") from exc
    token = body.get("access_token") if isinstance(body, dict) else None
    if not token:
        raise FatalSendError("Microsoft sign-in returned no access token.")
    return str(token)


def login_hint(host: str, auth: str = "password") -> str:
    """What usually fixes a refused login with this provider."""
    host = (host or "").lower()
    if host.endswith("gmail.com") or host.endswith("googlemail.com"):
        return ("Gmail needs an App password, not your normal password: turn on 2-Step Verification, then "
                "Google Account > Security > App passwords. Use your full Gmail address as the username.")
    if host.endswith("office365.com") or host.endswith("outlook.com"):
        if auth == "oauth2-microsoft":
            return ("Check that the app has the SMTP.SendAsApp permission with admin consent, that its service "
                    "principal was registered in Exchange Online and given access to this mailbox, and that "
                    "the username is that mailbox's address.")
        return ("Microsoft may have turned off password sign-in (basic authentication) for SMTP on this account, "
                "or Authenticated SMTP is disabled for the mailbox. For Microsoft 365, choose the "
                "\"Microsoft 365 (OAuth)\" provider; for Outlook.com, try an app password or a sending service.")
    if host.endswith("yahoo.com") or host.endswith("mail.me.com") or "zoho" in host:
        return "This provider needs an app password generated in your account's security settings."
    if host.endswith("sendgrid.net"):
        return "For SendGrid the username is the word apikey and the password is your API key."
    return "Check the username and password, and that the server allows SMTP sign-in."


class SmtpTransport:
    """One SMTP connection, reopened when the server drops it."""

    dry_run = False

    def __init__(self, settings: SmtpSettings, smtp_factory: Callable[..., smtplib.SMTP] | None = None,
                 token_fetcher: Callable[[SmtpSettings], str] | None = None):
        self.settings = settings
        self._factory = smtp_factory
        self._token_fetcher = token_fetcher or fetch_microsoft_token
        self._conn: smtplib.SMTP | None = None

    def _connect(self) -> smtplib.SMTP:
        s = self.settings
        context = ssl.create_default_context()
        try:
            if self._factory:
                conn = self._factory(s.host, s.port, timeout=s.timeout)
            elif s.security == "ssl":
                conn = smtplib.SMTP_SSL(s.host, s.port, timeout=s.timeout, context=context)
            else:
                conn = smtplib.SMTP(s.host, s.port, timeout=s.timeout)
            conn.ehlo()
            if s.security == "starttls":
                conn.starttls(context=context)
                conn.ehlo()
            if s.auth == "oauth2-microsoft":
                token = self._token_fetcher(s)
                xoauth2 = f"user={s.username}\x01auth=Bearer {token}\x01\x01"
                # On failure the server sends a 334 challenge with details; the client answers with an empty line.
                conn.auth("XOAUTH2", lambda challenge=None: xoauth2 if challenge is None else "",
                          initial_response_ok=True)
            elif s.username:
                conn.login(s.username, s.password)
        except smtplib.SMTPAuthenticationError as exc:
            raise FatalSendError(f"SMTP login refused for {s.username!r}: {exc.smtp_code} {_decode(exc.smtp_error)} "
                                 f"| {login_hint(s.host, s.auth)}") from exc
        except FatalSendError:
            raise
        except (OSError, smtplib.SMTPException) as exc:
            raise FatalSendError(f"Cannot connect to {s.host}:{s.port} ({s.security}): {exc}") from exc
        return conn

    def check(self) -> None:
        """Connect and sign in without sending anything. Raises FatalSendError."""
        if self._conn is None:
            self._conn = self._connect()
        try:
            self._conn.noop()
        except (OSError, smtplib.SMTPException) as exc:
            raise FatalSendError(f"The server dropped the connection after sign-in: {exc}") from exc

    def send(self, msg: EmailMessage) -> None:
        if self._conn is None:
            self._conn = self._connect()
        try:
            self._conn.send_message(msg)
        except smtplib.SMTPServerDisconnected:
            self._conn = None
            raise

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.quit()
            except (OSError, smtplib.SMTPException):
                pass
            self._conn = None


class OutboxTransport:
    """Dry run: write each message to an .eml file instead of sending it."""

    dry_run = True

    def __init__(self, folder: str | Path):
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        self.count = 0

    def send(self, msg: EmailMessage) -> None:
        self.count += 1
        to = re.sub(r"[^A-Za-z0-9@._-]+", "_", str(msg["To"]).split("<")[-1].rstrip(">"))
        lang = msg.get("Content-Language", "xx")
        (self.folder / f"{self.count:05d}_{lang}_{to}.eml").write_bytes(msg.as_bytes())

    def close(self) -> None:
        pass


class NullTransport:
    """Dry run without files (the web version): messages are built, checked and dropped."""

    dry_run = True

    def send(self, msg: EmailMessage) -> None:
        msg.as_bytes()  # still fails on anything that could not be sent

    def close(self) -> None:
        pass


# --------------------------------------------------------------------------- log
def read_sent(path: Path, campaign_id: str) -> set[str]:
    """Addresses the log already marks as sent for this campaign."""
    sent: set[str] = set()
    if path.is_file():
        with path.open(newline="", encoding="utf-8") as handle:
            for row in csv.DictReader(handle):
                if row.get("campaign") == campaign_id and row.get("status") == "sent":
                    sent.add((row.get("email") or "").lower())
    return sent


class SendLog:
    def __init__(self, path: Path, campaign_id: str):
        self.path = path
        self.campaign_id = campaign_id
        self.sent: set[str] = read_sent(path, campaign_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        is_new = not path.is_file() or path.stat().st_size == 0
        self._handle = path.open("a", newline="", encoding="utf-8")
        self._writer = csv.DictWriter(self._handle, fieldnames=LOG_FIELDS)
        if is_new:
            self._writer.writeheader()
            self._handle.flush()

    def write(self, **row: Any) -> None:
        row.setdefault("timestamp", datetime.now(timezone.utc).isoformat(timespec="seconds"))
        row.setdefault("campaign", self.campaign_id)
        self._writer.writerow({k: row.get(k, "") for k in LOG_FIELDS})
        self._handle.flush()
        if row.get("status") == "sent":
            self.sent.add(str(row.get("email", "")).lower())

    def close(self) -> None:
        self._handle.close()


# --------------------------------------------------------------------------- run
def _decode(value: Any) -> str:
    return value.decode(errors="replace") if isinstance(value, bytes) else str(value)


def _classify(exc: BaseException) -> str:
    """'retry', 'skip' (this recipient only) or 'stop' (the whole run)."""
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        codes = [code for code, _ in exc.recipients.values()]
        return "retry" if codes and all(400 <= c < 500 for c in codes) else "skip"
    if isinstance(exc, smtplib.SMTPSenderRefused):
        return "retry" if 400 <= exc.smtp_code < 500 else "stop"
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        return "stop"
    if isinstance(exc, smtplib.SMTPResponseException):
        if exc.smtp_code == 421 or 400 <= exc.smtp_code < 500:
            return "retry"
        return "skip"
    if isinstance(exc, (smtplib.SMTPServerDisconnected, ConnectionError, TimeoutError, OSError)):
        return "retry"
    return "skip"


def _describe(exc: BaseException) -> str:
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        return "; ".join(f"{addr}: {code} {_decode(msg)}" for addr, (code, msg) in exc.recipients.items())
    if isinstance(exc, smtplib.SMTPResponseException):
        return f"{exc.smtp_code} {_decode(exc.smtp_error)}"
    return f"{type(exc).__name__}: {exc}"


def _bounce_of(exc: BaseException) -> str:
    """hard | soft | block | "" for an SMTP rejection (see deliverability.classify_bounce)."""
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        kinds = {classify_bounce(code, _decode(text)) for code, text in exc.recipients.values()}
        return next((k for k in ("hard", "block", "soft") if k in kinds), "")
    if isinstance(exc, smtplib.SMTPResponseException):
        return classify_bounce(exc.smtp_code, _decode(exc.smtp_error))
    if isinstance(exc, (smtplib.SMTPServerDisconnected, ConnectionError, TimeoutError, OSError)):
        return "soft"
    return ""


@dataclass
class DeliveryResult:
    status: str  # sent | dry-run | bounced (address does not exist) | failed
    attempts: int
    error: str = ""
    bounce: str = ""  # hard | soft | block | ""


def deliver(msg: EmailMessage, transport: Any, max_retries: int,
            sleep: Callable[[float], None] = time.sleep) -> DeliveryResult:
    """Send one message with retries. Raises FatalSendError when the whole run must stop."""
    attempts, error, bounce = 0, "", ""
    while attempts <= max_retries:
        attempts += 1
        try:
            transport.send(msg)
            return DeliveryResult("dry-run" if transport.dry_run else "sent", attempts)
        except FatalSendError:
            raise
        except Exception as exc:  # noqa: BLE001 - classified below
            error = _describe(exc)
            action = _classify(exc)
            bounce = _bounce_of(exc)
            if action == "stop":
                raise FatalSendError(error, attempts=attempts) from exc
            if action == "skip" or attempts > max_retries:
                break
            sleep(min(2 ** attempts, 60))
    return DeliveryResult("bounced" if bounce == "hard" else "failed", attempts, error, bounce)


class ReputationGuard:
    """Stops a campaign before it hurts the sender's reputation.

    * Hard bounces above ``max_bounce_rate`` (after ``min_sample`` attempts): the list is old or bought.
    * ``stop_after_blocks`` refusals in a row (5.7.x, "spam", "blocked"): receivers distrust the sender now,
      and pushing on makes it worse.
    """

    def __init__(self, max_bounce_rate: float, min_sample: int, stop_after_blocks: int):
        self.max_bounce_rate = max_bounce_rate
        self.min_sample = max(1, min_sample)
        self.stop_after_blocks = stop_after_blocks
        self.attempted = self.hard = self.blocks_in_a_row = 0

    def record(self, result: DeliveryResult) -> str:
        """The reason to stop, or ""."""
        if result.status == "dry-run":
            return ""
        self.attempted += 1
        self.hard += result.status == "bounced"
        self.blocks_in_a_row = self.blocks_in_a_row + 1 if result.bounce == "block" else 0
        if self.stop_after_blocks and self.blocks_in_a_row >= self.stop_after_blocks:
            return (f"{self.blocks_in_a_row} emails in a row were refused as spam or by policy. Stop and check the "
                    "domain authentication (SPF, DKIM, DMARC) and the content before sending more.")
        if (self.max_bounce_rate > 0 and self.attempted >= self.min_sample
                and self.hard / self.attempted > self.max_bounce_rate):
            return (f"{self.hard} of {self.attempted} addresses bounced ({100 * self.hard / self.attempted:.0f}%, above "
                    f"{100 * self.max_bounce_rate:.0f}%). Clean the list before sending more: a high bounce rate "
                    "damages your sender reputation.")
        return ""


def append_suppressed(path: str | Path, email: str) -> None:
    """Add an address to a plain-text suppression list (one address per line)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    needs_newline = path.is_file() and path.stat().st_size > 0 and not path.read_bytes().endswith(b"\n")
    with path.open("a", encoding="utf-8") as handle:
        handle.write(("\n" if needs_newline else "") + f"{email}\n")


@dataclass
class RunSummary:
    counts: Counter = field(default_factory=Counter)
    by_language: Counter = field(default_factory=Counter)
    stopped_reason: str = ""
    log_file: str = ""
    outbox: str = ""


def run_campaign(
    contacts: Iterable[Contact],
    template: EmailTemplate,
    settings: Settings,
    transport: SmtpTransport | OutboxTransport,
    *,
    limit: int | None = None,
    only_languages: set[str] | None = None,
    on_progress: Callable[[int, Contact, str, str], None] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> RunSummary:
    summary = RunSummary(log_file=str(settings.path(settings.log_file)))
    if getattr(transport, "dry_run", False):
        summary.outbox = str(getattr(transport, "folder", ""))
    suppressed = load_email_set(settings.suppression_file)
    log = SendLog(settings.path(settings.log_file), settings.campaign_id)
    interval = 60.0 / settings.rate_per_minute if settings.rate_per_minute > 0 else 0.0
    guard = ReputationGuard(settings.max_bounce_rate, settings.bounce_min_sample, settings.stop_after_blocks)
    last_send = None
    processed = 0
    wanted = {lang.lower() for lang in only_languages} if only_languages else None
    try:
        for contact in contacts:
            if limit is not None and processed >= limit:
                break
            key = contact.email.lower()
            if key in suppressed:
                summary.counts["skipped: suppressed"] += 1
                log.write(email=contact.email, status="skipped-suppressed", source=contact.source)
                continue
            if key in log.sent:
                summary.counts["skipped: sent before"] += 1
                continue
            choice = template.choose_language(contact.language, contact.country, contact.email)
            if wanted and choice.language.lower() not in wanted:
                continue
            processed += 1
            base_row = dict(email=contact.email, language=choice.language, language_reason=choice.reason,
                            source=contact.source)
            try:
                msg = prepare_message(contact, template, settings, choice).message
            except TemplateError as exc:
                summary.counts["failed"] += 1
                log.write(**base_row, status="failed", error=f"template: {exc}")
                continue

            if not transport.dry_run and last_send is not None and interval:
                wait = interval - (clock() - last_send)
                if wait > 0:
                    sleep(wait)

            try:
                result = deliver(msg, transport, settings.max_retries, sleep)
            except FatalSendError as exc:
                if exc.attempts is not None:
                    log.write(**base_row, status="failed", attempts=exc.attempts, error=str(exc))
                raise
            last_send = clock()
            summary.counts[result.status] += 1
            if result.status not in {"failed", "bounced"}:
                summary.by_language[choice.language] += 1
            log.write(**base_row, status=result.status, attempts=result.attempts,
                      message_id=msg["Message-ID"], error=result.error, bounce=result.bounce)
            if result.status == "bounced" and settings.auto_suppress_bounces:
                suppressed.add(key)
                if settings.suppression_file:
                    append_suppressed(settings.suppression_file, contact.email)
            if on_progress:
                on_progress(processed, contact, choice.language,
                            result.status if not result.error else f"{result.status}: {result.error}")
            stop = guard.record(result)
            if stop:
                raise FatalSendError(stop)
    except FatalSendError as exc:
        summary.stopped_reason = str(exc)
    except KeyboardInterrupt:
        summary.stopped_reason = "stopped by user (Ctrl+C); run the same command again to continue"
    finally:
        log.close()
        transport.close()
    return summary
