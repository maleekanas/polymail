"""Sender settings typed in the web interface.

The website keeps no files and no database, so the settings a person enters in
"Sender settings" are checked here, encrypted with a key derived from the
server's SECRET_KEY, and handed back to the browser as one opaque token. The
browser stores the token and sends it with every API call in the
``X-Polymail-Sender`` header; only the server can read it, so the SMTP password
is never visible in the browser's storage.

A field left empty falls back to the Vercel environment variable of the same
meaning (FROM_EMAIL, SMTP_HOST, ...). The SMTP block is all-or-nothing: when a
server is typed in, none of the server-side SMTP credentials are used with it,
so a password set in Vercel can never be sent to a host typed in the browser.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
from typing import Any, Mapping

from cryptography.fernet import Fernet, InvalidToken

from polymail.importers import clean_email
from polymail.sender import AUTH_METHODS

# form field -> environment variable
SENDER_FIELDS = {
    "from_email": "FROM_EMAIL",
    "from_name": "FROM_NAME",
    "reply_to": "REPLY_TO",
    "sender_company": "SENDER_COMPANY",
    "sender_title": "SENDER_TITLE",
    "sender_phone": "SENDER_PHONE",
    "sender_address": "SENDER_ADDRESS",
    "rate_per_minute": "RATE_PER_MINUTE",
}
SMTP_FIELDS = {
    "smtp_host": "SMTP_HOST",
    "smtp_port": "SMTP_PORT",
    "smtp_security": "SMTP_SECURITY",
    "smtp_auth": "SMTP_AUTH",
    "smtp_username": "SMTP_USERNAME",
    "smtp_password": "SMTP_PASSWORD",
    "ms_tenant_id": "MS_TENANT_ID",
    "ms_client_id": "MS_CLIENT_ID",
    "ms_client_secret": "MS_CLIENT_SECRET",
}
FIELDS = {"provider": "", **SENDER_FIELDS, **SMTP_FIELDS}
SECRETS = ("smtp_password", "ms_client_secret")
# Ports SMTP servers listen on. Other ports can still be set in the Vercel environment variables.
SMTP_PORTS = {25, 465, 587, 2465, 2525, 2587, 8025}
MAX_LENGTH = {"sender_address": 300, "smtp_password": 500, "ms_client_secret": 500}
_HOST = re.compile(r"^(?=.{1,253}$)[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$")
_GUID_OR_DOMAIN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,252}$")
_PROVIDER = re.compile(r"^[a-z0-9-]{0,40}$")


class ProfileError(ValueError):
    pass


def _key(secret: str) -> bytes:
    raw = hmac.new(secret.encode(), b"polymail-sender-profile", hashlib.sha256).digest()
    return base64.urlsafe_b64encode(raw)


def seal(profile: Mapping[str, str], secret: str) -> str:
    return Fernet(_key(secret)).encrypt(json.dumps({"v": 1, "p": dict(profile)}).encode()).decode()


def unseal(token: str, secret: str) -> dict[str, str]:
    """The profile in a token, or ProfileError when it was made with another key or altered."""
    if not token:
        return {}
    try:
        data = json.loads(Fernet(_key(secret)).decrypt(token.encode()))
    except (InvalidToken, ValueError, TypeError) as exc:
        raise ProfileError("The saved sender settings cannot be read (the server's SECRET_KEY changed). "
                           "Enter them again in Sender settings.") from exc
    profile = data.get("p") if isinstance(data, dict) else None
    if not isinstance(profile, dict):
        raise ProfileError("The saved sender settings are damaged. Enter them again in Sender settings.")
    return {k: str(v) for k, v in profile.items() if k in FIELDS}


def clean(raw: Mapping[str, Any], previous: Mapping[str, str] | None = None) -> dict[str, str]:
    """Check what was typed. Empty secrets keep the previous value while the server and account stay the same."""
    previous = previous or {}
    profile: dict[str, str] = {}
    for name in FIELDS:
        value = raw.get(name)
        value = "" if value is None else str(value)
        if name not in SECRETS:
            value = re.sub(r"[\r\n\t]+", " ", value).strip()
        if len(value) > MAX_LENGTH.get(name, 200):
            raise ProfileError(f"{name.replace('_', ' ').capitalize()} is too long.")
        if value:
            profile[name] = value

    if not _PROVIDER.match(profile.get("provider", "")):
        profile.pop("provider", None)
    for name in ("from_email", "reply_to"):
        if name in profile:
            email = clean_email(profile[name])
            if not email:
                raise ProfileError(f"{'From address' if name == 'from_email' else 'Reply-to address'} is not a valid email address.")
            profile[name] = email
    if "rate_per_minute" in profile:
        try:
            rate = float(profile["rate_per_minute"])
        except ValueError as exc:
            raise ProfileError("Emails per minute must be a number.") from exc
        if not 0 < rate <= 600:
            raise ProfileError("Emails per minute must be between 1 and 600.")
        profile["rate_per_minute"] = f"{rate:g}"

    if "smtp_host" not in profile:
        if any(name in profile for name in SMTP_FIELDS):
            raise ProfileError("Enter the SMTP server (host), or clear the other SMTP fields to use the server's settings.")
        return profile

    host = profile["smtp_host"].lower().rstrip(".")
    if not _HOST.match(host):
        raise ProfileError("The SMTP server must be a host name such as smtp.gmail.com.")
    profile["smtp_host"] = host
    security = profile.setdefault("smtp_security", "starttls").lower()
    if security not in {"starttls", "ssl"}:
        raise ProfileError("Connection security must be STARTTLS or SSL/TLS.")
    profile["smtp_security"] = security
    try:
        port = int(profile.get("smtp_port") or (465 if security == "ssl" else 587))
    except ValueError as exc:
        raise ProfileError("The SMTP port must be a number.") from exc
    if port not in SMTP_PORTS:
        raise ProfileError(f"Port {port} is not an SMTP port. Use 587 (STARTTLS) or 465 (SSL/TLS); "
                           "providers also use " + ", ".join(str(p) for p in sorted(SMTP_PORTS - {465, 587})) + ".")
    profile["smtp_port"] = str(port)
    auth = profile.setdefault("smtp_auth", "password").lower()
    if auth not in AUTH_METHODS:
        raise ProfileError("Unknown sign-in method.")
    profile["smtp_auth"] = auth

    same_account = (previous.get("smtp_host") == host
                    and previous.get("smtp_username", "") == profile.get("smtp_username", ""))
    if auth == "password":
        for name in ("ms_tenant_id", "ms_client_id", "ms_client_secret"):
            profile.pop(name, None)
        if "smtp_password" not in profile and same_account and previous.get("smtp_password"):
            profile["smtp_password"] = previous["smtp_password"]
        if profile.get("smtp_username") and "smtp_password" not in profile:
            raise ProfileError("Enter the SMTP password (or app password / API key).")
    else:
        profile.pop("smtp_password", None)
        if ("ms_client_secret" not in profile and same_account and previous.get("ms_client_secret")
                and previous.get("ms_tenant_id") == profile.get("ms_tenant_id")
                and previous.get("ms_client_id") == profile.get("ms_client_id")):
            profile["ms_client_secret"] = previous["ms_client_secret"]
        for name, label in (("smtp_username", "the mailbox address (username)"), ("ms_tenant_id", "the tenant ID"),
                            ("ms_client_id", "the application (client) ID"), ("ms_client_secret", "the client secret")):
            if name not in profile:
                raise ProfileError(f"Microsoft 365 OAuth needs {label}.")
        if not _GUID_OR_DOMAIN.match(profile["ms_tenant_id"]):
            raise ProfileError("The tenant ID must be a GUID or a domain such as contoso.onmicrosoft.com.")
    return profile


def merged_env(env: Mapping[str, str], profile: Mapping[str, str]) -> dict[str, str]:
    """Environment variables with the browser's settings on top."""
    merged = dict(env)
    for name, var in SENDER_FIELDS.items():
        if profile.get(name):
            merged[var] = profile[name]
    if profile.get("smtp_host"):
        for var in SMTP_FIELDS.values():
            merged.pop(var, None)
        for name, var in SMTP_FIELDS.items():
            if profile.get(name):
                merged[var] = profile[name]
    return merged


def public_view(env: Mapping[str, str], profile: Mapping[str, str]) -> dict[str, Any]:
    """What the form shows: every value in use except the secrets, and where it comes from."""
    merged = merged_env(env, profile)
    form = {name: merged.get(var, "") for name, var in {**SENDER_FIELDS, **SMTP_FIELDS}.items() if name not in SECRETS}
    form["provider"] = profile.get("provider", "")
    form["smtp_password_set"] = bool(merged.get("SMTP_PASSWORD"))
    form["ms_client_secret_set"] = bool(merged.get("MS_CLIENT_SECRET"))
    smtp_source = "browser" if profile.get("smtp_host") else ("server" if env.get("SMTP_HOST") else "none")
    sender_source = ("browser" if profile.get("from_email")
                     else ("server" if env.get("FROM_EMAIL") else "none"))
    return dict(form=form, smtp_source=smtp_source, sender_source=sender_source)
