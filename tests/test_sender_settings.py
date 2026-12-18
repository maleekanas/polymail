"""Sender settings typed in the browser: saved as an encrypted token, used for every send."""
import base64
import smtplib

import pytest

from polymail.profile import ProfileError, clean, merged_env, seal, unseal
from polymail.web import create_app

H = {"X-Polymail": "1"}
HTTPS = "https://localhost"
BASE = {"APP_PASSWORD": "pw", "SECRET_KEY": "k" * 32, "UNSUBSCRIBE_SECRET": "u" * 32, "RATE_PER_MINUTE": "0"}
GMAIL = {"provider": "gmail", "from_email": "me@gmail.com", "from_name": "Me", "sender_company": "Me Co",
         "sender_address": "1 Road", "smtp_host": "smtp.gmail.com", "smtp_port": "587", "smtp_security": "starttls",
         "smtp_auth": "password", "smtp_username": "me@gmail.com", "smtp_password": "abcd efgh ijkl mnop"}
CONTACT = {"email": "ana@example.es", "first_name": "Ana", "language": "es"}


class Recorder:
    """A fake SMTP server that remembers where it was asked to connect and how it was signed into."""
    connections: list = []
    sent: list = []
    refuse_login = False

    def __init__(self, host, port, timeout=None):
        self.record = {"host": host, "port": port}
        Recorder.connections.append(self.record)

    def ehlo(self):
        pass

    def starttls(self, context=None):
        self.record["tls"] = True

    def login(self, user, password):
        if Recorder.refuse_login:
            raise smtplib.SMTPAuthenticationError(535, b"5.7.8 Username and Password not accepted")
        self.record["login"] = (user, password)

    def auth(self, mechanism, authobject, initial_response_ok=True):
        self.record["auth"] = (mechanism, authobject())

    def noop(self):
        return 250, b"OK"

    def send_message(self, msg):
        Recorder.sent.append(msg)

    def quit(self):
        pass


@pytest.fixture(autouse=True)
def reset():
    Recorder.connections, Recorder.sent, Recorder.refuse_login = [], [], False


def make(env=None, **kwargs):
    app = create_app({**BASE, **(env or {})}, smtp_factory=Recorder, sleep=lambda s: None, kv=None, **kwargs)
    client = app.test_client()
    assert client.post("/api/login", json={"password": "pw"}, headers=H, base_url=HTTPS).status_code == 200
    return client


def call(client, path, payload=None, token=""):
    headers = {**H, **({"X-Polymail-Sender": token} if token else {})}
    if payload is None:
        return client.get(path, headers=headers, base_url=HTTPS)
    return client.post(path, json=payload, headers=headers, base_url=HTTPS)


def save(client, profile, token=""):
    r = call(client, "/api/sender", {"profile": profile}, token)
    assert r.status_code == 200, r.json
    return r


# ------------------------------------------------------------------ the form
def test_without_any_settings_the_page_asks_for_a_sender():
    r = call(make(), "/api/config")
    assert r.json["sender"] is None
    assert any("Sender settings" in p for p in r.json["problems"])
    assert r.json["setup"]["sender_source"] == "none"


def test_saved_settings_are_encrypted_and_used_for_sending():
    c = make()
    r = save(c, GMAIL)
    token = r.json["token"]
    assert "abcd" not in token and "abcd" not in base64.urlsafe_b64decode(token + "==").decode("latin-1")
    assert "abcd" not in r.get_data(as_text=True)  # the password never comes back
    assert r.json["config"]["sender"]["from_email"] == "me@gmail.com"
    assert r.json["config"]["setup"]["form"]["smtp_password_set"] is True

    sent = call(c, "/api/send", {"campaign": "c1", "contacts": [CONTACT]}, token)
    assert sent.json["results"][0]["status"] == "sent", sent.json
    assert Recorder.connections[0]["host"] == "smtp.gmail.com" and Recorder.connections[0]["tls"]
    assert Recorder.connections[0]["login"] == ("me@gmail.com", "abcd efgh ijkl mnop")
    assert Recorder.sent[0]["From"] == "Me <me@gmail.com>"


def test_a_token_from_another_server_key_is_refused_and_reported():
    token = seal(GMAIL, "another key")
    c = make()
    assert call(c, "/api/send", {"campaign": "c1", "contacts": [CONTACT]}, token).status_code == 409
    config = call(c, "/api/config", token=token).json
    assert config["saved_unreadable"] is True


def test_empty_password_keeps_the_saved_one_for_the_same_account_only():
    c = make()
    token = save(c, GMAIL).json["token"]
    token = save(c, {**GMAIL, "from_name": "New name", "smtp_password": ""}, token).json["token"]
    assert unseal(token, BASE["SECRET_KEY"])["smtp_password"] == "abcd efgh ijkl mnop"
    r = call(c, "/api/sender", {"profile": {**GMAIL, "smtp_username": "other@gmail.com", "smtp_password": ""}}, token)
    assert r.status_code == 400 and "password" in r.json["error"]


def test_connection_test_signs_in_without_sending():
    c = make()
    r = call(c, "/api/sender/verify", {"profile": GMAIL})
    assert r.status_code == 200 and r.json["ok"]
    assert Recorder.connections[0]["login"][0] == "me@gmail.com" and Recorder.sent == []


def test_refused_gmail_login_explains_app_passwords():
    Recorder.refuse_login = True
    r = call(make(), "/api/sender/verify", {"profile": GMAIL})
    assert r.status_code == 502 and "App password" in r.json["error"]


def test_gmail_from_another_address_gets_a_warning():
    c = make()
    r = save(c, {**GMAIL, "from_email": "sales@mycompany.com"})
    assert any("alias" in p for p in r.json["config"]["problems"])


def test_microsoft_365_oauth_signs_in_with_xoauth2():
    seen = []

    def fetch(settings):
        seen.append((settings.oauth_tenant, settings.oauth_client_id, settings.oauth_client_secret))
        return "token-123"

    c = make(token_fetcher=fetch)
    profile = {"provider": "m365-oauth", "from_email": "me@contoso.com", "smtp_host": "smtp.office365.com",
               "smtp_port": "587", "smtp_security": "starttls", "smtp_auth": "oauth2-microsoft",
               "smtp_username": "me@contoso.com", "ms_tenant_id": "contoso.onmicrosoft.com",
               "ms_client_id": "11111111-2222-3333-4444-555555555555", "ms_client_secret": "s3cret"}
    token = save(c, profile).json["token"]
    assert call(c, "/api/send", {"campaign": "c1", "contacts": [CONTACT]}, token).json["results"][0]["status"] == "sent"
    assert seen == [("contoso.onmicrosoft.com", "11111111-2222-3333-4444-555555555555", "s3cret")]
    assert Recorder.connections[0]["auth"] == ("XOAUTH2", "user=me@contoso.com\x01auth=Bearer token-123\x01\x01")
    assert "login" not in Recorder.connections[0]


def test_server_password_is_never_sent_to_a_host_typed_in_the_browser():
    env = {"SMTP_HOST": "smtp.company.example", "SMTP_USERNAME": "svc", "SMTP_PASSWORD": "server-secret",
           "FROM_EMAIL": "svc@company.example"}
    merged = merged_env(env, clean({"smtp_host": "smtp.attacker.example", "from_email": "x@y.example"}))
    assert merged["SMTP_HOST"] == "smtp.attacker.example"
    assert "SMTP_PASSWORD" not in merged and "SMTP_USERNAME" not in merged


def test_environment_variables_fill_the_fields_left_empty():
    env = {"SMTP_HOST": "smtp.company.example", "SMTP_USERNAME": "svc", "SMTP_PASSWORD": "server-secret",
           "FROM_EMAIL": "svc@company.example", "FROM_NAME": "Company"}
    c = make(env)
    r = save(c, {"from_email": "me@company.example"})
    config = r.json["config"]
    assert config["sender"] == {"from_email": "me@company.example", "from_name": "Company", "reply_to": "",
                                "template_vars": ["from_email", "from_name"]}
    assert config["smtp"]["host"] == "smtp.company.example" and config["setup"]["smtp_source"] == "server"
    assert "server-secret" not in r.get_data(as_text=True)


@pytest.mark.parametrize("bad, message", [
    ({"smtp_host": "smtp.gmail.com", "smtp_port": "22"}, "not an SMTP port"),
    ({"smtp_host": "http://evil/"}, "host name"),
    ({"smtp_host": "smtp.x.example", "smtp_security": "none"}, "STARTTLS"),
    ({"from_email": "not an address"}, "valid email"),
    ({"smtp_username": "me"}, "SMTP server"),
    ({"smtp_host": "smtp.x.example", "smtp_auth": "oauth2-microsoft", "smtp_username": "a@b.example",
      "ms_tenant_id": "x/../y", "ms_client_id": "c", "ms_client_secret": "s"}, "tenant ID"),
])
def test_bad_values_are_refused(bad, message):
    with pytest.raises(ProfileError, match=message):
        clean(bad)


def test_microsoft_token_request():
    import io
    import json
    from urllib.parse import parse_qs

    from polymail.sender import SmtpSettings, fetch_microsoft_token

    seen = {}

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def opener(request, timeout=None):
        seen["url"], seen["form"] = request.full_url, parse_qs(request.data.decode())
        return Resp(json.dumps({"access_token": "abc"}).encode())

    s = SmtpSettings(host="smtp.office365.com", username="me@contoso.com", auth="oauth2-microsoft",
                     oauth_tenant="contoso.onmicrosoft.com", oauth_client_id="cid", oauth_client_secret="sec")
    assert fetch_microsoft_token(s, opener) == "abc"
    assert seen["url"] == "https://login.microsoftonline.com/contoso.onmicrosoft.com/oauth2/v2.0/token"
    assert seen["form"]["scope"] == ["https://outlook.office365.com/.default"]
    assert seen["form"]["grant_type"] == ["client_credentials"]
