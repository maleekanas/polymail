"""The polymail web interface: a Flask app for Vercel (or any WSGI host).

The browser holds the work: imported contacts, the template being edited and
the campaign log. The server is stateless. Each request does one small job
(import files, render a preview, send one batch) inside a serverless
function's time limit. The browser sends the next batch until the list is done.

Configuration comes from environment variables (see .env.example) and from the
"Sender settings" form, whose values the browser keeps as a token only the
server can decrypt (see polymail.profile). SMTP passwords never reach the
browser in readable form. Every /api call needs the signed-in
session cookie and an ``X-Polymail: 1`` header, which a form on another site
cannot set (CSRF guard).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import smtplib
import time
import urllib.request
from collections import Counter
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from functools import wraps
from pathlib import Path
from typing import Any, Callable, Mapping

from flask import Flask, Response, jsonify, request, send_from_directory, session
from markupsafe import Markup, escape
from werkzeug.exceptions import HTTPException, RequestEntityTooLarge

from polymail.ai import DEFAULT_MODEL, AiError, ai_segments, gateway_token
from polymail.deliverability import Resolver, check_addresses, check_domain, content_report
from polymail.importers import (Contact, ImportErrorWithHint, clean_email, load_contacts_from_bytes,
                                SUPPORTED)
from polymail.language import LanguageChoice, is_rtl
from polymail.profile import ProfileError, clean as clean_profile, merged_env, public_view, seal, unseal
from polymail.render import EmailTemplate, TemplateError, model_to_yaml, spec_to_model
from polymail.sender import (ConfigError, FatalSendError, NullTransport, Settings, SmtpSettings, SmtpTransport,
                             _header_text,
                             deliver, prepare_message, settings_from_env, unsubscribe_link, unsubscribe_token)

ROOT = Path(__file__).resolve().parent.parent
PUBLIC = ROOT / "public"
TEMPLATES = ROOT / "templates"
DEFAULT_TEMPLATE = TEMPLATES / "prospect_intro"
MAX_BATCH = 200
MAX_FIELD = 1000  # characters kept per contact field coming from the browser
SAMPLE = dict(email="jane.doe@example.com", first_name="Jane", last_name="Doe", company="Example Corp",
              title="Head of Operations", source="sample")

CSP = ("default-src 'self'; img-src 'self' data: https:; style-src 'self' 'unsafe-inline'; "
       "script-src 'self'; connect-src 'self'; frame-src 'self' about:; frame-ancestors 'none'; "
       "base-uri 'none'; form-action 'self'; object-src 'none'")


# --------------------------------------------------------------------------- unsubscribe store
class KvStore:
    """Unsubscribed addresses in an Upstash / Vercel KV Redis database, over its REST API."""

    KEY = "polymail:suppressed"

    def __init__(self, url: str, token: str, opener: Callable[..., Any] = urllib.request.urlopen):
        self.url = url.rstrip("/")
        self.token = token
        self._open = opener

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "KvStore | None":
        url = env.get("KV_REST_API_URL") or env.get("UPSTASH_REDIS_REST_URL")
        token = env.get("KV_REST_API_TOKEN") or env.get("UPSTASH_REDIS_REST_TOKEN")
        return cls(url, token) if url and token and url.startswith("https://") else None

    def _command(self, *args: str) -> Any:
        req = urllib.request.Request(self.url, data=json.dumps(list(args)).encode(), method="POST",
                                     headers={"Authorization": f"Bearer {self.token}",
                                              "Content-Type": "application/json"})
        with self._open(req, timeout=10) as resp:
            body = json.loads(resp.read().decode())
        if isinstance(body, dict) and body.get("error"):
            raise RuntimeError(f"KV error: {body['error']}")
        return body.get("result") if isinstance(body, dict) else body

    def add(self, email: str) -> None:
        self._command("SADD", self.KEY, email.lower())

    def members(self) -> set[str]:
        return set(self._command("SMEMBERS", self.KEY) or [])

    def which_suppressed(self, emails: list[str]) -> set[str]:
        emails = [e.lower() for e in emails]
        if not emails:
            return set()
        flags = self._command("SMISMEMBER", self.KEY, *emails) or []
        return {e for e, flag in zip(emails, flags) if flag}


# --------------------------------------------------------------------------- unsubscribe page text
_UNSUB_TEXT = {
    "en": ("Unsubscribe", "Stop emails to {email}?", "Unsubscribe", "You are unsubscribed. {email} will not get these emails again.",
           "This link is not valid. Reply to the email with the word \"unsubscribe\" instead.",
           "We could not record your request. Please email {contact} with the word \"unsubscribe\"."),
    "fr": ("Désabonnement", "Ne plus envoyer d'e-mails à {email} ?", "Me désabonner", "C'est fait. {email} ne recevra plus ces e-mails.",
           "Ce lien n'est pas valide. Répondez à l'e-mail avec le mot « désabonner ».",
           "Votre demande n'a pas pu être enregistrée. Écrivez « désabonner » à {contact}."),
    "es": ("Darse de baja", "¿Dejar de enviar correos a {email}?", "Darme de baja", "Listo. {email} no recibirá más estos correos.",
           "Este enlace no es válido. Responda al correo con la palabra «baja».",
           "No pudimos registrar su solicitud. Escriba «baja» a {contact}."),
    "de": ("Abmelden", "Keine E-Mails mehr an {email} senden?", "Abmelden", "Erledigt. {email} erhält diese E-Mails nicht mehr.",
           "Dieser Link ist ungültig. Antworten Sie auf die E-Mail mit dem Wort „abmelden“.",
           "Ihre Anfrage konnte nicht gespeichert werden. Schreiben Sie „abmelden“ an {contact}."),
    "pt": ("Cancelar inscrição", "Parar de enviar e-mails para {email}?", "Cancelar inscrição",
           "Pronto. {email} não receberá mais estes e-mails.",
           "Este link não é válido. Responda ao e-mail com a palavra \"cancelar\".",
           "Não foi possível registrar o pedido. Escreva \"cancelar\" para {contact}."),
    "ar": ("إلغاء الاشتراك", "إيقاف الرسائل إلى {email}؟", "إلغاء الاشتراك", "تم. لن يتلقى {email} هذه الرسائل مرة أخرى.",
           "هذا الرابط غير صالح. يُرجى الرد على الرسالة بكلمة \"إلغاء\".",
           "تعذّر تسجيل طلبك. يُرجى مراسلة {contact} بكلمة \"إلغاء\"."),
}


def _unsub_page(lang: str, body: str, form: bool = False, status: int = 200) -> Response:
    base = (lang or "en").lower().split("-")[0]
    title = _UNSUB_TEXT.get(base, _UNSUB_TEXT["en"])[0]
    direction = "rtl" if is_rtl(base) else "ltr"
    button = ""
    if form:
        label = _UNSUB_TEXT.get(base, _UNSUB_TEXT["en"])[2]
        button = f'<form method="post"><button type="submit">{escape(label)}</button></form>'
    page = f"""<!DOCTYPE html>
<html lang="{escape(base)}" dir="{direction}"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><meta name="robots" content="noindex">
<title>{escape(title)}</title>
<style>body{{font:16px/1.5 system-ui,sans-serif;background:#f4f5f7;color:#1f2328;margin:0;padding:48px 16px}}
main{{max-width:440px;margin:auto;background:#fff;border-radius:12px;padding:32px;box-shadow:0 1px 3px #0002}}
h1{{font-size:20px;margin:0 0 12px}}button{{font:inherit;background:#1f2328;color:#fff;border:0;border-radius:8px;
padding:10px 18px;cursor:pointer;margin-top:12px}}</style></head>
<body><main><h1>{escape(title)}</h1><p>{body}</p>{button}</main></body></html>"""
    return Response(page, status=status, mimetype="text/html")


# --------------------------------------------------------------------------- helpers
def _derived(secret: str, purpose: str) -> str:
    return hmac.new(secret.encode(), purpose.encode(), hashlib.sha256).hexdigest()


def _contact_from_json(data: Any) -> Contact | None:
    """A contact sent back by the browser. Returns None when the address is not valid."""
    if not isinstance(data, dict):
        return None
    email = clean_email(str(data.get("email") or ""))
    if not email:
        return None

    def text(name: str) -> str:
        return str(data.get(name) or "")[:MAX_FIELD]

    extra_raw = data.get("extra") if isinstance(data.get("extra"), dict) else {}
    extra = {str(k)[:100]: str(v)[:MAX_FIELD] for k, v in list(extra_raw.items())[:100]}
    return Contact(email=email, language=text("language"), first_name=text("first_name"),
                   last_name=text("last_name"), company=text("company"), country=text("country"),
                   title=text("title"), extra=extra, source=text("source"))


def _contact_json(contact: Contact) -> dict[str, Any]:
    return dict(email=contact.email, language=contact.language, first_name=contact.first_name,
                last_name=contact.last_name, company=contact.company, country=contact.country,
                title=contact.title, extra=contact.extra, source=contact.source)


def _flag(value: Any) -> bool:
    return str(value).lower() in {"1", "true", "yes", "on"}


class ApiError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


# --------------------------------------------------------------------------- app
def create_app(env: Mapping[str, str] | None = None, *, smtp_factory: Callable[..., smtplib.SMTP] | None = None,
               token_fetcher: Callable[[SmtpSettings], str] | None = None, kv: KvStore | None = None, sleep: Callable[[float], None] = time.sleep,
               clock: Callable[[], float] = time.monotonic, resolver: Resolver | None = None,
               ai_opener: Callable[..., Any] = urllib.request.urlopen) -> Flask:
    env = dict(os.environ if env is None else env)
    resolver = resolver or Resolver([u for u in (env.get("DOH_URL"),) if u] or
                                    ["https://cloudflare-dns.com/dns-query", "https://dns.google/resolve"])
    app = Flask(__name__, static_folder=None)

    password = env.get("APP_PASSWORD", "")
    secret = env.get("SECRET_KEY") or (_derived(password, "polymail-session") if password else secrets.token_hex(32))
    unsubscribe_secret = env.get("UNSUBSCRIBE_SECRET") or _derived(secret, "polymail-unsubscribe")
    password_tag = _derived(secret, "password:" + password)[:16]  # a new APP_PASSWORD signs everyone out
    max_duration = int(env.get("MAX_DURATION") or 60)
    send_budget = max(8.0, max_duration - 15.0)
    kv = kv if kv is not None else KvStore.from_env(env)

    app.config.update(
        SECRET_KEY=secret,
        SESSION_COOKIE_NAME="polymail_session",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=env.get("INSECURE_COOKIES") != "1",
        PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
        MAX_CONTENT_LENGTH=int(float(env.get("MAX_UPLOAD_MB") or 4.4) * 1024 * 1024),
        JSON_SORT_KEYS=False,
    )
    app.json.sort_keys = False  # keep languages and keys in the order the template gives them

    def base_url() -> str:
        configured = env.get("PUBLIC_BASE_URL") or (
            f"https://{env['VERCEL_PROJECT_PRODUCTION_URL']}" if env.get("VERCEL_PROJECT_PRODUCTION_URL") else "")
        return (configured or request.host_url).rstrip("/")

    def profile() -> dict[str, str]:
        """The sender settings typed in this browser (X-Polymail-Sender header)."""
        try:
            return unseal(request.headers.get("X-Polymail-Sender", ""), secret)
        except ProfileError as exc:
            raise ApiError(str(exc), 409) from exc

    def transport_for(settings: Settings) -> SmtpTransport:
        return SmtpTransport(settings.smtp, smtp_factory, token_fetcher)

    def settings_for(campaign: str = "campaign", sender: Mapping[str, str] | None = None,
                     placeholder: bool = False) -> Settings:
        """Settings for this request: environment variables, overridden by the browser's sender settings.

        With ``placeholder``, a missing sender is replaced by example values, so the template
        studio can preview before the sender is set up. Never used to send.
        """
        if sender is None:
            sender = profile() if request.path.startswith("/api/") else {}
        merged = merged_env(env, sender)
        if placeholder and "@" not in (merged.get("FROM_EMAIL") or ""):
            merged.update(FROM_EMAIL="you@example.com", FROM_NAME=merged.get("FROM_NAME") or "Your Name",
                          SENDER_COMPANY=merged.get("SENDER_COMPANY") or "Your Company",
                          SENDER_ADDRESS=merged.get("SENDER_ADDRESS") or "1 Example Street, Your City")
        try:
            settings = settings_from_env(merged, campaign_id=campaign or "campaign")
        except ConfigError as exc:
            raise ApiError(str(exc), 503) from exc
        settings.unsubscribe_secret = unsubscribe_secret
        settings.unsubscribe_url = (f"{base_url()}/unsubscribe?email={{email}}&token={{token}}"
                                    f"&campaign={{campaign}}&lang={{lang}}")
        return settings

    def load_template(payload: Mapping[str, Any] | None, guess_from_domain: bool) -> EmailTemplate:
        payload = payload or {}
        try:
            if isinstance(payload.get("model"), dict):
                payload = {**payload, "yaml": model_to_yaml(payload["model"])}
            if payload.get("yaml") or payload.get("html"):
                html_layout, text_layout = str(payload.get("html") or ""), str(payload.get("text") or "")
                if not html_layout.strip():  # no layout of its own: the built-in studio design
                    html_layout = (DEFAULT_TEMPLATE / "layout.html.j2").read_text(encoding="utf-8")
                    text_layout = (DEFAULT_TEMPLATE / "layout.txt.j2").read_text(encoding="utf-8")
                return EmailTemplate.from_strings(str(payload.get("yaml") or ""), html_layout,
                                                  text_layout or None,
                                                  use_email_domain=guess_from_domain)
            return EmailTemplate(DEFAULT_TEMPLATE, use_email_domain=guess_from_domain)
        except TemplateError as exc:
            raise ApiError(f"Template: {exc}") from exc

    def body() -> dict[str, Any]:
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            raise ApiError("Expected a JSON object.")
        return data

    def template_from_body(data: Mapping[str, Any]) -> EmailTemplate:
        options = data.get("options") if isinstance(data.get("options"), dict) else {}
        return load_template(data.get("template") if isinstance(data.get("template"), dict) else None,
                             _flag(options.get("guess_from_domain")))

    def signed_in() -> bool:
        return bool(password) and session.get("auth") is True and session.get("v") == password_tag

    def api(view: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(view)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            if not signed_in():
                return jsonify(error="Please sign in."), 401
            return view(*args, **kwargs)
        return wrapper

    # ------------------------------------------------------------------ guards and headers
    @app.before_request
    def csrf_guard() -> Any:
        if request.path.startswith("/api/") and request.headers.get("X-Polymail") != "1":
            return jsonify(error="Missing X-Polymail header."), 403
        return None

    @app.after_request
    def security_headers(resp: Response) -> Response:
        resp.headers.setdefault("Content-Security-Policy", CSP)
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Referrer-Policy", "no-referrer")
        if request.path.startswith(("/api/", "/unsubscribe")):
            resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.errorhandler(ApiError)
    def api_error(exc: ApiError) -> Any:
        return jsonify(error=str(exc)), exc.status

    @app.errorhandler(RequestEntityTooLarge)
    def too_large(exc: Exception) -> Any:
        limit = app.config["MAX_CONTENT_LENGTH"] / 1024 / 1024
        return jsonify(error=f"Upload too large: the limit is {limit:.1f} MB per request. "
                             "Split the list into smaller files and import them one at a time."), 413

    @app.errorhandler(Exception)
    def unexpected(exc: Exception) -> Any:
        if isinstance(exc, HTTPException):
            if request.path.startswith("/api/"):
                return jsonify(error=exc.description), exc.code
            return exc
        app.logger.exception("Unhandled error")
        return jsonify(error=f"Server error: {type(exc).__name__}"), 500

    # ------------------------------------------------------------------ pages (local dev; Vercel serves public/ itself)
    @app.get("/")
    def index() -> Any:
        return send_from_directory(PUBLIC, "index.html")

    @app.get("/<path:filename>")
    def public_file(filename: str) -> Any:
        return send_from_directory(PUBLIC, filename)

    # ------------------------------------------------------------------ session
    @app.get("/api/session")
    def session_state() -> Any:
        return jsonify(authenticated=signed_in(), configured=bool(password))

    @app.post("/api/login")
    def login() -> Any:
        if not password:
            return jsonify(error="APP_PASSWORD is not set on the server. Add it in the Vercel project settings."), 503
        given = str(body().get("password") or "")
        if not hmac.compare_digest(hashlib.sha256(given.encode()).digest(),
                                   hashlib.sha256(password.encode()).digest()):
            sleep(1.0)  # slows down guessing
            return jsonify(error="Wrong password."), 401
        session.clear()
        session.permanent = True
        session.update(auth=True, v=password_tag)
        return jsonify(authenticated=True)

    @app.post("/api/logout")
    def logout() -> Any:
        session.clear()
        return jsonify(authenticated=False)

    # ------------------------------------------------------------------ configuration
    @app.get("/api/config")
    @api
    def config() -> Any:
        return jsonify(config_payload())

    def config_payload(sender: Mapping[str, str] | None = None) -> dict[str, Any]:
        problems: list[str] = []
        saved_unreadable = ""
        if sender is None:
            try:
                sender = profile()
            except ApiError as exc:
                sender, saved_unreadable = {}, str(exc)
                problems.append(saved_unreadable)
        try:
            settings = settings_for(sender=sender)
        except ApiError as exc:
            settings = None
            message = str(exc)
            if message == "FROM_EMAIL is not set.":
                message = "No sender yet: open Sender settings and enter your From address and SMTP server."
            problems.append(message)
        if settings and not settings.smtp.host:
            problems.append("No SMTP server: previews and dry runs work, sending does not. "
                            "Enter one in Sender settings.")
        if settings and settings.smtp.auth == "password" and settings.smtp.username and not settings.smtp.password:
            problems.append("An SMTP username is set but the password is empty.")
        if not env.get("SECRET_KEY"):
            problems.append("SECRET_KEY is not set: sessions are signed with a key made from APP_PASSWORD.")
        if not env.get("UNSUBSCRIBE_SECRET"):
            problems.append("UNSUBSCRIBE_SECRET is not set: unsubscribe links stop working if SECRET_KEY changes.")
        if settings and settings.smtp.host:
            warning = sender_warning(settings)
            if warning:
                problems.append(warning)
        rate = settings.rate_per_minute if settings else 30.0
        batch = max(1, min(MAX_BATCH, int(send_budget * rate / 60))) if rate > 0 else MAX_BATCH
        # The public unsubscribe page has no browser settings: it can only email you through the server's own SMTP.
        server_smtp = bool(env.get("SMTP_HOST") and env.get("FROM_EMAIL"))
        unsub_mode = "kv" if kv else ("email" if server_smtp else "none")
        if unsub_mode == "email":
            problems.append("No KV database: unsubscribe requests are emailed to you, add them to the suppression list.")
        if unsub_mode == "none" and settings and settings.smtp.host:
            problems.append("Unsubscribe clicks cannot be recorded yet: connect an Upstash Redis (KV) database to the "
                            "Vercel project (Storage), or also set the SMTP settings as Vercel environment variables. "
                            "Until then, people can still unsubscribe by replying.")
        return dict(
            sender=dict(from_email=settings.from_email, from_name=settings.from_name, reply_to=settings.reply_to,
                        template_vars=sorted(settings.template_vars)) if settings else None,
            smtp=dict(host=settings.smtp.host, port=settings.smtp.port, security=settings.smtp.security,
                      auth=settings.smtp.auth, username=settings.smtp.username,
                      password_set=bool(settings.smtp.password or settings.smtp.oauth_client_secret))
            if settings else None,
            setup=public_view(env, sender), saved_unreadable=bool(saved_unreadable),
            rate_per_minute=rate, batch_size=batch, send_budget_seconds=send_budget,
            max_upload_mb=round(app.config["MAX_CONTENT_LENGTH"] / 1024 / 1024, 1),
            unsubscribe=dict(mode=unsub_mode, url=f"{base_url()}/unsubscribe"),
            supported_files=sorted(SUPPORTED), problems=problems,
            ai=dict(available=bool(gateway_token(env, request.headers))),
        )

    def sender_warning(settings: Settings) -> str:
        host, user, sender = settings.smtp.host, settings.smtp.username.lower(), settings.from_email.lower()
        personal = ("smtp.gmail.com", "smtp-mail.outlook.com", "smtp.office365.com", "smtp.mail.yahoo.com",
                    "smtp.mail.me.com")
        if host in personal and user and "@" in user and user != sender:
            return (f"{host} sends only from the signed-in account ({user}) or an alias you have added to it. "
                    f"If {sender} is not one, messages are rejected or rewritten.")
        return ""

    # ------------------------------------------------------------------ sender settings typed in the browser
    def submitted_profile(data: Mapping[str, Any]) -> dict[str, str]:
        raw = data.get("profile")
        if not isinstance(raw, dict):
            raise ApiError("Expected the sender settings.")
        try:
            previous = profile()
        except ApiError:
            previous = {}
        try:
            return clean_profile(raw, previous)
        except ProfileError as exc:
            raise ApiError(str(exc)) from exc

    @app.post("/api/sender")
    @api
    def save_sender() -> Any:
        sender = submitted_profile(body())
        if not sender:
            return jsonify(token="", config=config_payload({}))
        return jsonify(token=seal(sender, secret), config=config_payload(sender))

    @app.post("/api/sender/verify")
    @api
    def verify_sender() -> Any:
        data = body()
        sender = submitted_profile(data) if isinstance(data.get("profile"), dict) else profile()
        settings = settings_for("verify", sender)
        if not settings.smtp.host:
            raise ApiError("Enter the SMTP server first.")
        transport = transport_for(settings)
        try:
            transport.check()
        except FatalSendError as exc:
            raise ApiError(str(exc), 502) from exc
        finally:
            transport.close()
        signed = (f"signed in as {settings.smtp.username}" if settings.smtp.username
                  else "connected without signing in")
        return jsonify(ok=True, message=f"{settings.smtp.host}:{settings.smtp.port} accepted the connection and "
                                        f"{signed}. Send yourself a test email to check delivery.",
                       warning=sender_warning(settings))

    @app.get("/api/template/default")
    @api
    def default_template() -> Any:
        def read(name: str) -> str:
            path = DEFAULT_TEMPLATE / name
            return path.read_text(encoding="utf-8") if path.is_file() else ""
        return jsonify(yaml=read("template.yaml"), html=read("layout.html.j2"), text=read("layout.txt.j2"))

    def starters() -> list[Path]:
        return sorted((p for p in TEMPLATES.iterdir() if (p / "template.yaml").is_file() and not p.name.startswith("_")),
                      key=lambda p: (p != DEFAULT_TEMPLATE, p.name))

    @app.get("/api/template/gallery")
    @api
    def template_gallery() -> Any:
        items = []
        for folder in starters():
            try:
                template = EmailTemplate(folder)
                model = spec_to_model((folder / "template.yaml").read_text(encoding="utf-8"))
            except TemplateError:
                continue
            items.append(dict(id=folder.name, name=template.name, description=model["description"],
                              languages=template.languages, theme=template.design["theme"],
                              brand_color=template.design["brand_color"],
                              background_color=template.design["background_color"]))
        return jsonify(templates=items)

    @app.get("/api/template/starter/<name>")
    @api
    def template_starter(name: str) -> Any:
        folder = next((p for p in starters() if p.name == name), None)
        if folder is None:
            raise ApiError("No such starter template.", 404)

        def read(file: str) -> str:
            path = folder / file
            return path.read_text(encoding="utf-8") if path.is_file() else ""
        return jsonify(yaml=read("template.yaml"), html=read("layout.html.j2"), text=read("layout.txt.j2"))

    @app.post("/api/template/parse")
    @api
    def template_parse() -> Any:
        try:
            return jsonify(model=spec_to_model(str(body().get("yaml") or "")))
        except TemplateError as exc:
            raise ApiError(str(exc)) from exc

    @app.post("/api/template/build")
    @api
    def template_build() -> Any:
        try:
            return jsonify(yaml=model_to_yaml(body().get("model")))
        except TemplateError as exc:
            raise ApiError(str(exc)) from exc

    def template_info(template: EmailTemplate) -> dict[str, Any]:
        return dict(name=template.name, languages=template.languages, default_language=template.default_language,
                    problems=template.check(), variables=sorted(template.variables_used()),
                    uses_design=any("design." in source for source in template._layout_sources.values()))

    @app.post("/api/template/check")
    @api
    def check_template() -> Any:
        return jsonify(template_info(template_from_body(body())))

    # ------------------------------------------------------------------ import
    @app.post("/api/inspect")
    @api
    def inspect() -> Any:
        uploads = [f for f in request.files.getlist("files") if f and f.filename]
        if not uploads:
            raise ApiError("Choose at least one contact file.")
        guess = _flag(request.form.get("guess_from_domain"))
        template_payload = {k: request.form.get(f"template_{k}", "") for k in ("yaml", "html", "text")}
        template = load_template(template_payload, guess)
        try:
            result = load_contacts_from_bytes([(Path(f.filename).name, f.read()) for f in uploads],
                                              sheet=request.form.get("sheet") or None)
        except ImportErrorWithHint as exc:
            raise ApiError(str(exc)) from exc
        contacts, plan = [], Counter()
        for contact in result.contacts:
            choice = template.choose_language(contact.language, contact.country, contact.email)
            plan[choice.language] += 1
            contacts.append({**_contact_json(contact), "chosen": choice.language, "reason": choice.reason})
        return jsonify(
            contacts=contacts,
            rejected=[dict(source=r.source, reason=r.reason) for r in result.rejected],
            columns=result.columns, merged_duplicates=result.merged_duplicates,
            plan=dict(plan.most_common()), template=template_info(template),
        )

    # ------------------------------------------------------------------ preview and test
    def contact_and_choice(data: Mapping[str, Any], template: EmailTemplate) -> tuple[Contact, LanguageChoice]:
        contact = _contact_from_json(data.get("contact")) or Contact(**SAMPLE)
        language = str(data.get("language") or "")
        if language:
            if language not in template.languages:
                raise ApiError(f"The template has no {language!r} translation.")
            return contact, LanguageChoice(language, "chosen in preview", language)
        return contact, template.choose_language(contact.language, contact.country, contact.email)

    @app.post("/api/preview")
    @api
    def preview() -> Any:
        data = body()
        template = template_from_body(data)
        contact, choice = contact_and_choice(data, template)
        settings = settings_for(str(data.get("campaign") or "preview"), placeholder=True)
        try:
            prepared = prepare_message(contact, template, settings, choice)
        except TemplateError as exc:
            raise ApiError(f"Template: {exc}") from exc
        msg = prepared.message
        return jsonify(language=choice.language, reason=choice.reason, direction=choice.direction,
                       placeholder_sender=settings.from_email == "you@example.com",
                       subject=prepared.rendered.subject, preheader=prepared.rendered.preheader,
                       html=prepared.rendered.html, text=prepared.rendered.text,
                       headers={k: str(msg[k]) for k in ("From", "To", "Reply-To", "Subject", "List-Unsubscribe",
                                                         "Content-Language") if msg[k]})

    @app.post("/api/test")
    @api
    def send_test() -> Any:
        data = body()
        to = clean_email(str(data.get("to") or ""))
        if not to:
            raise ApiError("Enter a valid address to send the test to.")
        template = template_from_body(data)
        contact, choice = contact_and_choice(data, template)
        contact.email = to
        settings = settings_for(str(data.get("campaign") or "test"))
        if not settings.smtp.host:
            raise ApiError("No SMTP server: enter one in Sender settings.", 503)
        try:
            prepared = prepare_message(contact, template, settings, choice)
        except TemplateError as exc:
            raise ApiError(f"Template: {exc}") from exc
        msg = prepared.message
        msg.replace_header("Subject", "[TEST] " + prepared.rendered.subject)
        transport = transport_for(settings)
        try:
            result = deliver(msg, transport, max_retries=1, sleep=sleep)
        except FatalSendError as exc:
            raise ApiError(str(exc), 502) from exc
        finally:
            transport.close()
        if result.status != "sent":
            raise ApiError(f"Not sent: {result.error}", 502)
        return jsonify(status="sent", to=to, language=choice.language, subject=str(msg["Subject"]))

    # ------------------------------------------------------------------ campaign batches
    @app.post("/api/send")
    @api
    def send_batch() -> Any:
        data = body()
        batch = data.get("contacts")
        if not isinstance(batch, list) or not batch:
            raise ApiError("No contacts in this batch.")
        if len(batch) > MAX_BATCH:
            raise ApiError(f"At most {MAX_BATCH} contacts per batch.")
        campaign = _header_text(str(data.get("campaign") or "")).strip()[:100]
        if not campaign:
            raise ApiError("Give the campaign a name: it keeps re-runs from emailing anyone twice.")
        dry_run = bool(data.get("dry_run"))
        template = template_from_body(data)
        settings = settings_for(campaign, placeholder=dry_run)
        if not dry_run and not settings.smtp.host:
            raise ApiError("No SMTP server: enter one in Sender settings.", 503)

        contacts = [(raw, _contact_from_json(raw)) for raw in batch]
        try:
            suppressed = kv.which_suppressed([c.email for _, c in contacts if c]) if kv else set()
        except Exception as exc:  # noqa: BLE001 - never send when the unsubscribe list cannot be read
            raise ApiError(f"Cannot read the unsubscribe list ({type(exc).__name__}); nothing was sent.", 502) from exc

        transport = NullTransport() if dry_run else transport_for(settings)
        interval = 60.0 / settings.rate_per_minute if settings.rate_per_minute > 0 else 0.0
        started, last_send = clock(), None
        rows: list[dict[str, Any]] = []
        processed, stopped = 0, ""
        try:
            stop_after_blocks = max(0, min(50, int(data.get("stop_after_blocks", settings.stop_after_blocks))))
        except (TypeError, ValueError):
            stop_after_blocks = settings.stop_after_blocks
        blocks_before = data.get("blocks_in_a_row", 0)
        blocks_in_a_row = blocks_before if isinstance(blocks_before, int) and 0 <= blocks_before < 1000 else 0

        def row(contact_email: str, status: str, **extra: Any) -> None:
            rows.append(dict(timestamp=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                             campaign=campaign, email=contact_email, status=status, **extra))

        try:
            for raw, contact in contacts:
                if processed and clock() - started > send_budget:
                    break  # the browser sends the rest in the next request
                processed += 1
                if contact is None:
                    row(str((raw or {}).get("email", ""))[:200] if isinstance(raw, dict) else "", "failed",
                        error="invalid email address")
                    continue
                source = contact.source
                if contact.email.lower() in suppressed:
                    row(contact.email, "skipped-suppressed", source=source, error="unsubscribed")
                    continue
                choice = template.choose_language(contact.language, contact.country, contact.email)
                base = dict(language=choice.language, language_reason=choice.reason, source=source)
                try:
                    msg = prepare_message(contact, template, settings, choice).message
                except TemplateError as exc:
                    row(contact.email, "failed", error=f"template: {exc}", **base)
                    continue
                if not dry_run and last_send is not None and interval:
                    wait = interval - (clock() - last_send)
                    if wait > 0:
                        sleep(wait)
                try:
                    result = deliver(msg, transport, settings.max_retries, sleep)
                except FatalSendError as exc:
                    stopped = str(exc)
                    if exc.attempts is not None:
                        row(contact.email, "failed", attempts=exc.attempts, error=stopped, **base)
                    else:
                        processed -= 1  # never attempted: the browser keeps it for the next try
                    break
                last_send = clock()
                row(contact.email, result.status, attempts=result.attempts, message_id=str(msg["Message-ID"]),
                    error=result.error, bounce=result.bounce, **base)
                if result.status == "bounced" and kv:
                    try:
                        kv.add(contact.email.lower())  # the address does not exist: never email it again
                    except Exception:  # noqa: BLE001 - the browser also adds it to its Do-not-email list
                        pass
                blocks_in_a_row = blocks_in_a_row + 1 if result.bounce == "block" else 0
                if stop_after_blocks and blocks_in_a_row >= stop_after_blocks:
                    stopped = (f"{blocks_in_a_row} emails in a row were refused as spam or by policy. Check the "
                               "Deliverability page (domain authentication and content) before sending more.")
                    break
        finally:
            transport.close()
        return jsonify(results=rows, processed=processed, stopped=stopped, dry_run=dry_run,
                       blocks_in_a_row=blocks_in_a_row)

    # ------------------------------------------------------------------ deliverability
    @app.post("/api/deliverability/domain")
    @api
    def deliverability_domain() -> Any:
        data = body()
        settings = settings_for("check", placeholder=True)
        from_email = str(data.get("from_email") or "").strip()[:254] or settings.from_email
        if from_email == "you@example.com":
            raise ApiError("Enter your From address in Sender settings first.")
        selector = str(data.get("dkim_selector") or "").strip()[:63]
        unsubscribe = settings.unsubscribe_url.startswith("https://") if settings.unsubscribe_url else False
        try:
            report = check_domain(from_email, smtp_host=settings.smtp.host, dkim_selectors=[selector] if selector else [],
                                  one_click_unsubscribe=unsubscribe, resolver=resolver)
        except ValueError as exc:
            raise ApiError(str(exc)) from exc
        return jsonify(report)

    @app.post("/api/deliverability/addresses")
    @api
    def deliverability_addresses() -> Any:
        emails = body().get("emails")
        if not isinstance(emails, list) or not emails:
            raise ApiError("No addresses to check.")
        if len(emails) > 1000:
            raise ApiError("At most 1000 addresses per request.")
        cleaned = [str(e)[:254] for e in emails if isinstance(e, str)]
        return jsonify(results=check_addresses(cleaned, resolver, time_budget=min(25.0, send_budget)))

    @app.post("/api/deliverability/content")
    @api
    def deliverability_content() -> Any:
        data = body()
        template = template_from_body(data)
        contact = _contact_from_json(data.get("contact")) or Contact(**SAMPLE)
        settings = settings_for(str(data.get("campaign") or "check"), placeholder=True)
        address = str(settings.template_vars.get("sender_address") or "")
        if settings.from_email == "you@example.com" and not env.get("SENDER_ADDRESS"):
            address = ""  # the placeholder address does not count
        languages = []
        for language in template.languages:
            choice = LanguageChoice(language, "content check", language)
            try:
                prepared = prepare_message(contact, template, settings, choice)
            except TemplateError as exc:
                languages.append(dict(language=language, subject="", score=0,
                                      issues=[dict(level="error", message=f"Template: {exc}")]))
                continue
            r = prepared.rendered
            unsub = unsubscribe_link(settings, contact.email, language) if settings.unsubscribe_url else ""
            report = content_report(r.subject, r.preheader, r.html, r.text, unsubscribe_url=unsub,
                                    sender_address=address)
            languages.append(dict(language=language, subject=r.subject, **report))
        score = min((l["score"] for l in languages), default=0)
        return jsonify(languages=languages, score=score)

    @app.get("/api/suppressed")
    @api
    def suppressed_list() -> Any:
        if not kv:
            return jsonify(mode="none", emails=[])
        try:
            return jsonify(mode="kv", emails=sorted(kv.members()))
        except Exception as exc:  # noqa: BLE001
            raise ApiError(f"Cannot read the unsubscribe list: {type(exc).__name__}", 502) from exc

    # ------------------------------------------------------------------ public unsubscribe page
    @app.post("/api/segments/ai")
    @api
    def segments_ai() -> Any:
        data = body()
        try:
            segments = ai_segments(str(data.get("mode") or ""), str(data.get("prompt") or ""), data.get("profile"),
                                   gateway_token(env, request.headers), model=env.get("AI_MODEL") or DEFAULT_MODEL,
                                   opener=ai_opener)
        except AiError as exc:
            raise ApiError(str(exc), exc.status) from exc
        return jsonify(segments=segments)

    @app.route("/unsubscribe", methods=["GET", "POST"])
    def unsubscribe() -> Any:
        email = clean_email(request.args.get("email", "")) or ""
        token = request.args.get("token", "")
        lang = request.args.get("lang", "en")
        text = _UNSUB_TEXT.get(lang.lower().split("-")[0], _UNSUB_TEXT["en"])
        valid = bool(email) and hmac.compare_digest(unsubscribe_token(email, unsubscribe_secret), token)
        if not valid:
            return _unsub_page(lang, escape(text[4]), status=400)
        def with_email(sentence: str) -> str:
            return str(escape(sentence)).replace("{email}", str(Markup("<b>{}</b>").format(email)))

        if request.method == "GET":
            return _unsub_page(lang, with_email(text[1]), form=True)
        try:
            record_unsubscribe(email, request.args.get("campaign", ""))
        except Exception:  # noqa: BLE001 - tell the person how else to opt out
            app.logger.exception("Could not record an unsubscribe")
            contact = env.get("REPLY_TO") or env.get("FROM_EMAIL") or "the sender"
            return _unsub_page(lang, str(escape(text[5].format(contact=contact))), status=500)
        return _unsub_page(lang, with_email(text[3]))

    def record_unsubscribe(email: str, campaign: str) -> None:
        if kv:
            kv.add(email)
            return
        settings = settings_for("unsubscribe", {})
        if not settings.smtp.host:
            raise RuntimeError("no KV database and no SMTP server to record the request")
        notify = clean_email(env.get("UNSUBSCRIBE_NOTIFY_EMAIL") or "") or settings.reply_to or settings.from_email
        msg = EmailMessage()
        msg["From"] = settings.from_email
        msg["To"] = notify
        msg["Subject"] = f"Unsubscribe: {email}"
        msg.set_content(f"{email} asked to stop receiving emails"
                        f"{f' (campaign {_header_text(campaign)[:100]})' if campaign else ''}.\n\n"
                        "Add the address to the suppression list in polymail before your next send.\n")
        transport = transport_for(settings)
        try:
            result = deliver(msg, transport, max_retries=1, sleep=sleep)
        finally:
            transport.close()
        if result.status != "sent":
            raise RuntimeError(result.error)

    return app
