"""Audience segments: the rule engine, validation, engagement data and the AI helper endpoint."""
import datetime as dt
import io
import json
import urllib.error

import pytest

from polymail.ai import AiError, Gateway, ai_segments, clean_profile, gateway_token, gateways
from polymail.importers import Contact
from polymail.segments import (SegmentError, clean_segment, contact_record, describe, engagement_from_logs,
                               segment_matches)
from polymail.web import create_app

TODAY = dt.date(2026, 12, 23)
H = {"X-Polymail": "1"}
ENV = {"APP_PASSWORD": "pw", "SECRET_KEY": "k" * 32, "UNSUBSCRIBE_SECRET": "u" * 32}
PROFILE = {"total": 3, "fields": [
    {"name": "country", "type": "text", "filled": 3, "distinct": 2, "top": [{"value": "DE", "count": 2}]},
    {"name": "plan", "type": "text", "filled": 3, "distinct": 2},
    {"name": "emails_sent", "type": "number", "filled": 3, "distinct": 2, "min": "0", "max": "4"},
    {"name": "email", "type": "text", "filled": 3, "distinct": 3, "top": [{"value": "a@x.de", "count": 1}]},
]}


def seg(rules, match="all"):
    return clean_segment({"name": "t", "match": match, "rules": rules})


REC = {"country": "DE", "plan": "Pro", "score": "72", "last_open": "2026-12-10", "vip": "yes", "empty": ""}


@pytest.mark.parametrize("rule,expected", [
    ({"field": "country", "op": "is", "value": "de"}, True),
    ({"field": "country", "op": "is_not", "value": "DE"}, False),
    ({"field": "plan", "op": "contains", "value": "pr"}, True),
    ({"field": "country", "op": "in", "value": ["AT", "de"]}, True),
    ({"field": "country", "op": "not_in", "value": "AT, CH"}, True),
    ({"field": "score", "op": "gte", "value": "72"}, True),
    ({"field": "score", "op": "lt", "value": "50"}, False),
    ({"field": "plan", "op": "gt", "value": "1"}, False),  # text is never a number
    ({"field": "last_open", "op": "within_last_days", "value": "30"}, True),
    ({"field": "last_open", "op": "within_last_days", "value": "7"}, False),
    ({"field": "empty", "op": "not_within_last_days", "value": "30"}, True),  # never = not recently
    ({"field": "last_open", "op": "after", "value": "2026-12-01"}, True),
    ({"field": "vip", "op": "is_true"}, True),
    ({"field": "empty", "op": "is_not_set"}, True),
    ({"field": "missing", "op": "is_false"}, True),
])
def test_rules(rule, expected):
    assert segment_matches(seg([rule]), REC, TODAY) is expected


def test_all_any_and_empty():
    yes, no = {"field": "country", "op": "is", "value": "DE"}, {"field": "plan", "op": "is", "value": "Free"}
    assert not segment_matches(seg([yes, no]), REC, TODAY)
    assert segment_matches(seg([yes, no], "any"), REC, TODAY)
    assert segment_matches(seg([]), REC, TODAY)


@pytest.mark.parametrize("bad", [
    {"field": "score", "op": "gt", "value": "lots"},
    {"field": "d", "op": "within_last_days", "value": "-3"},
    {"field": "d", "op": "before", "value": "yesterday"},
    {"field": "c", "op": "in", "value": []},
    {"field": "c", "op": "drop_table"},
    {"field": "", "op": "is", "value": "x"},
])
def test_validation_rejects(bad):
    with pytest.raises(SegmentError):
        seg([bad])


def test_validation_limits_and_known_fields():
    with pytest.raises(SegmentError):
        seg([{"field": "c", "op": "is_set"}] * 21)
    with pytest.raises(SegmentError, match="unknown field"):
        clean_segment({"rules": [{"field": "secret", "op": "is_set"}]}, known_fields=["country"])
    out = clean_segment({"name": "x" * 500, "rules": [{"field": "c", "op": "is_set", "value": "ignored"}]})
    assert len(out["name"]) == 80 and out["rules"] == [{"field": "c", "op": "is_set"}]


def test_engagement_and_record():
    rows = [
        {"email": "A@x.de", "status": "sent", "campaign": "jan", "timestamp": "2026-01-05T10:00:00+00:00"},
        {"email": "a@x.de", "status": "sent", "campaign": "feb", "timestamp": "2026-02-05T10:00:00+00:00"},
        {"email": "a@x.de", "status": "failed", "campaign": "mar", "timestamp": "2026-03-05T10:00:00+00:00"},
        {"email": "a@x.de", "status": "skipped", "campaign": "apr", "timestamp": "2026-04-05"},
    ]
    eng = engagement_from_logs(rows)["a@x.de"]
    assert eng == {"emails_sent": 2, "failed_sends": 1, "campaigns": ["jan", "feb"], "last_emailed": "2026-02-05"}
    record = contact_record(Contact(email="a@X.de", country="DE", extra={"plan": "Pro"}), "de", eng, unsubscribed=True)
    assert record["email_domain"] == "x.de" and record["plan"] == "Pro" and record["unsubscribed"] == "true"
    s = seg([{"field": "emails_sent", "op": "lt", "value": "3"}, {"field": "unsubscribed", "op": "is_false"}])
    assert not segment_matches(s, record, TODAY)
    assert describe(s) == "emails_sent < 3 and unsubscribed is no"


def test_profile_hides_personal_values():
    fields, total = clean_profile(PROFILE)
    by = {f["name"]: f for f in fields}
    assert total == 3 and "top" not in by["email"] and by["country"]["top"] == [{"value": "DE", "count": 2}]
    with pytest.raises(AiError):
        clean_profile({"fields": []})


def test_gateway_token_order():
    assert gateway_token({"AI_GATEWAY_API_KEY": "key"}, {"x-vercel-oidc-token": "oidc"}) == "key"
    assert gateway_token({}, {"x-vercel-oidc-token": "oidc"}) == "oidc"


VERCEL = Gateway("Vercel AI Gateway", "https://vercel.test/v1/chat/completions", "tok", "openai/gpt-5.4-mini",
                 "Check AI_GATEWAY_API_KEY.")
NEON = Gateway("Neon AI Gateway", "https://neon.test/v1/chat/completions", "neon-tok", "gpt-5-4-mini",
               "Check NEON_AI_GATEWAY_TOKEN.")


class FakeGateway:
    def __init__(self, segments=None, error=None):
        self.segments, self.error, self.requests = segments, error, []

    def __call__(self, request, timeout=None):
        self.requests.append(json.loads(request.data))
        if self.error:
            raise self.error
        content = json.dumps({"segments": self.segments})
        return io.BytesIO(json.dumps({"choices": [{"message": {"content": content}}]}).encode())


GOOD = {"name": "German Pro", "description": "Pro customers in Germany.", "match": "all",
        "rules": [{"field": "country", "op": "in", "values": ["DE"]}, {"field": "emails_sent", "op": "lt", "values": ["3"]}]}
INVALID = {"name": "Bad", "description": "", "match": "all", "rules": [{"field": "password", "op": "is", "values": ["x"]}]}


def test_ai_segments_validates_model_output():
    fake = FakeGateway([GOOD, INVALID])
    out = ai_segments("suggest", "", PROFILE, [VERCEL], opener=fake)
    assert out == [{"name": "German Pro", "description": "Pro customers in Germany.", "match": "all",
                    "rules": [{"field": "country", "op": "in", "value": ["DE"]},
                              {"field": "emails_sent", "op": "lt", "value": "3"}]}]
    sent = json.dumps(fake.requests[0])
    assert "a@x.de" not in sent  # personal values never reach the model
    schema = fake.requests[0]["response_format"]["json_schema"]["schema"]
    assert schema["properties"]["segments"]["items"]["properties"]["rules"]["items"]["properties"]["field"]["enum"] == \
        ["country", "plan", "emails_sent", "email"]


def test_ai_segments_errors():
    with pytest.raises(AiError) as exc:
        ai_segments("build", "", PROFILE, [VERCEL], opener=FakeGateway([GOOD]))
    assert exc.value.status == 400
    with pytest.raises(AiError) as exc:
        ai_segments("build", "germans", PROFILE, [], opener=FakeGateway([GOOD]))
    assert exc.value.status == 503
    with pytest.raises(AiError) as exc:
        ai_segments("build", "x", PROFILE, [VERCEL], opener=FakeGateway([INVALID]))
    assert exc.value.status == 422
    err = urllib.error.HTTPError("u", 429, "busy", {}, None)
    with pytest.raises(AiError) as exc:
        ai_segments("build", "x", PROFILE, [VERCEL], opener=FakeGateway(error=err))
    assert exc.value.status == 429


VERIFY = b'{"error":{"message":"To use free AI Gateway credit, add a credit card in the Vercel dashboard.",' \
         b'"type":"customer_verification_required"}}'


def http_error(code, body=b""):
    return urllib.error.HTTPError("u", code, "err", {}, io.BytesIO(body))


class RoutedGateway:
    """Fails or answers per gateway URL, so fallback order can be checked."""
    def __init__(self, errors):
        self.errors, self.calls = errors, []

    def __call__(self, request, timeout=None):
        self.calls.append((request.full_url, json.loads(request.data)["model"], request.get_header("Authorization")))
        if request.full_url in self.errors:
            raise self.errors[request.full_url]
        content = json.dumps({"segments": [GOOD]})
        return io.BytesIO(json.dumps({"choices": [{"message": {"content": content}}]}).encode())


def test_billing_block_is_not_reported_as_a_bad_credential():
    with pytest.raises(AiError) as exc:
        ai_segments("build", "x", PROFILE, [VERCEL], opener=RoutedGateway({VERCEL.url: http_error(403, VERIFY)}))
    message = str(exc.value)
    assert exc.value.status == 503 and "refused the credential" not in message
    assert "billing" in message and "add a credit card" in message
    with pytest.raises(AiError) as exc:
        ai_segments("build", "x", PROFILE, [VERCEL], opener=RoutedGateway({VERCEL.url: http_error(401)}))
    assert "refused the credential" in str(exc.value)


def test_falls_back_to_neon_with_its_own_model_and_token():
    fake = RoutedGateway({VERCEL.url: http_error(403, VERIFY)})
    out = ai_segments("build", "x", PROFILE, [VERCEL, NEON], opener=fake)
    assert out[0]["name"] == "German Pro"
    assert fake.calls == [(VERCEL.url, "openai/gpt-5.4-mini", "Bearer tok"),
                          (NEON.url, "gpt-5-4-mini", "Bearer neon-tok")]


def test_all_gateways_failing_names_each_cause():
    fake = RoutedGateway({VERCEL.url: http_error(403, VERIFY), NEON.url: http_error(402)})
    with pytest.raises(AiError) as exc:
        ai_segments("build", "x", PROFILE, [VERCEL, NEON], opener=fake)
    assert exc.value.status == 503
    assert "Vercel AI Gateway is blocked by a billing setting" in str(exc.value)
    assert "Neon AI Gateway has no usable credit" in str(exc.value)


def test_unusable_answer_does_not_fall_back():
    with pytest.raises(AiError) as exc:
        ai_segments("build", "x", PROFILE, [VERCEL, NEON], opener=FakeGateway([INVALID]))
    assert exc.value.status == 422


def test_gateways_from_env():
    assert gateways({}) == []
    neon = {"NEON_AI_GATEWAY_BASE_URL": "https://neon.example/ai/", "NEON_AI_GATEWAY_TOKEN": "n"}
    found = gateways({"AI_GATEWAY_API_KEY": "key", **neon})
    assert [g.name for g in found] == ["Vercel AI Gateway", "Neon AI Gateway"]
    assert found[1].url == "https://neon.example/ai/v1/chat/completions" and found[1].model == "gpt-5-4-mini"
    assert [g.name for g in gateways(neon)] == ["Neon AI Gateway"]
    assert gateways({"NEON_AI_GATEWAY_BASE_URL": "http://insecure", "NEON_AI_GATEWAY_TOKEN": "n"}) == []
    assert "token=" not in repr(found[1])


def login(client):
    client.post("/api/login", json={"password": "pw"}, headers=H, base_url="https://localhost")


def test_endpoint_requires_login_and_works():
    fake = FakeGateway([GOOD])
    client = create_app({**ENV, "AI_GATEWAY_API_KEY": "key"}, ai_opener=fake).test_client()
    body = {"mode": "build", "prompt": "Pro customers in Germany", "profile": PROFILE}
    assert client.post("/api/segments/ai", json=body, headers=H, base_url="https://localhost").status_code == 401
    login(client)
    res = client.post("/api/segments/ai", json=body, headers=H, base_url="https://localhost")
    assert res.status_code == 200 and res.get_json()["segments"][0]["name"] == "German Pro"
    assert len(fake.requests) == 1


def test_endpoint_without_credential():
    client = create_app(ENV, ai_opener=FakeGateway([GOOD])).test_client()
    login(client)
    res = client.post("/api/segments/ai", json={"mode": "suggest", "profile": PROFILE}, headers=H,
                      base_url="https://localhost")
    assert res.status_code == 503 and "AI_GATEWAY_API_KEY" in res.get_json()["error"]
