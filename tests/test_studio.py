"""Template studio: design settings, starter templates and the JSON model of template.yaml."""
from pathlib import Path

import pytest

from polymail.importers import Contact
from polymail.language import LanguageChoice
from polymail.render import DESIGN_DEFAULTS, EmailTemplate, TemplateError, clean_design, model_to_yaml, spec_to_model
from tests.test_web import ENV, H, HTTPS, login, make_client

TEMPLATES = Path(__file__).resolve().parent.parent / "templates"
STARTERS = sorted(p for p in TEMPLATES.iterdir() if (p / "template.yaml").is_file())


def test_clean_design_rejects_unsafe_values():
    d = clean_design({"brand_color": "red;background:url(x)", "logo_url": "javascript:alert(1)",
                      "header_image_url": 'https://x.test/a.png" onerror="x', "theme": "<b>",
                      "font_size": "999", "corner_radius": -5, "font": "comic", "show_signature": "no"})
    assert d["brand_color"] == DESIGN_DEFAULTS["brand_color"]
    assert d["logo_url"] == "" and d["header_image_url"] == ""
    assert d["theme"] == "classic" and d["font"] == "system"
    assert d["font_size"] == 22 and d["corner_radius"] == 0
    assert d["show_signature"] is False


def test_clean_design_keeps_good_values_and_picks_readable_button_text():
    d = clean_design({"brand_color": "#FFEE00", "logo_url": "https://cdn.test/logo.png", "theme": "banner",
                      "button_style": "pill"})
    assert d["brand_color"] == "#ffee00" and d["on_brand_color"] == "#111827"
    assert d["logo_url"] == "https://cdn.test/logo.png" and d["button_radius"] == 999
    assert clean_design({"brand_color": "#1e3a8a"})["on_brand_color"] == "#ffffff"


def test_every_starter_uses_the_same_studio_layout():
    reference = (TEMPLATES / "prospect_intro" / "layout.html.j2").read_text(encoding="utf-8")
    reference_txt = (TEMPLATES / "prospect_intro" / "layout.txt.j2").read_text(encoding="utf-8")
    assert len(STARTERS) >= 4
    for folder in STARTERS:
        assert (folder / "layout.html.j2").read_text(encoding="utf-8") == reference, folder.name
        assert (folder / "layout.txt.j2").read_text(encoding="utf-8") == reference_txt, folder.name


@pytest.mark.parametrize("folder", STARTERS, ids=lambda p: p.name)
def test_starters_render_in_every_language(folder):
    template = EmailTemplate(folder)
    assert template.check() == []
    contact = Contact(email="ana@example.com", first_name="Ana", last_name="Ruiz", company="Ejemplo SA")
    ctx = {**contact.template_vars(), "from_name": "Sam", "sender_company": "Us Inc", "sender_address": "1 Road",
           "unsubscribe_url": "https://u.test/x"}
    for language in template.languages:
        out = template.render(ctx, LanguageChoice(language, "test", language))
        assert out.subject and "{{" not in out.html and "{%" not in out.html
        assert template.design["brand_color"] in out.html
        assert "https://u.test/x" in out.html and "https://u.test/x" in out.text
        assert f'lang="{language}"' in out.html


def test_design_reaches_the_html_and_rtl_flips_alignment():
    spec = (TEMPLATES / "prospect_intro" / "template.yaml").read_text(encoding="utf-8")
    model = spec_to_model(spec)
    model["design"].update(theme="banner", brand_color="#aa0000", logo_url="https://cdn.test/logo.png")
    model["translations"]["en"]["headline"] = "Big news"
    template = EmailTemplate.from_strings(model_to_yaml(model),
                                          (TEMPLATES / "prospect_intro" / "layout.html.j2").read_text(encoding="utf-8"))
    html = template.render({"from_name": "Sam"}, LanguageChoice("en", "t", "en")).html
    assert "#aa0000" in html and "https://cdn.test/logo.png" in html and "Big news" in html
    rtl = template.render({"from_name": "Sam"}, LanguageChoice("ar", "t", "ar")).html
    assert 'dir="rtl"' in rtl and "text-align:right" in rtl


def test_model_round_trip_keeps_everything():
    for folder in STARTERS:
        model = spec_to_model((folder / "template.yaml").read_text(encoding="utf-8"))
        again = spec_to_model(model_to_yaml(model))
        assert again == model, folder.name


def test_model_to_yaml_refuses_bad_names():
    with pytest.raises(TemplateError):
        model_to_yaml({"translations": {"en": {"bad key": "x"}}})
    with pytest.raises(TemplateError):
        model_to_yaml({"translations": {"en": {"subject": "x"}}, "default_language": "fr"})
    with pytest.raises(TemplateError):
        model_to_yaml({"translations": {}})


@pytest.fixture
def client():
    c = make_client()
    assert login(c).status_code == 200
    return c


def test_gallery_and_starter_endpoints(client):
    r = client.get("/api/template/gallery", headers=H, base_url=HTTPS)
    items = r.get_json()["templates"]
    assert items[0]["id"] == "prospect_intro"
    assert {"product_announcement", "event_invitation", "follow_up"} <= {i["id"] for i in items}
    r = client.get("/api/template/starter/event_invitation", headers=H, base_url=HTTPS)
    assert "Event invitation" in r.get_json()["yaml"]
    assert client.get("/api/template/starter/..%2Fpolymail", headers=H, base_url=HTTPS).status_code == 404


def test_parse_build_and_preview_from_model(client):
    yaml_text = client.get("/api/template/starter/product_announcement", headers=H, base_url=HTTPS).get_json()["yaml"]
    model = client.post("/api/template/parse", json={"yaml": yaml_text}, headers=H, base_url=HTTPS).get_json()["model"]
    assert model["design"]["theme"] == "banner" and "headline" in model["translations"]["fr"]
    model["translations"]["en"]["subject"] = "Hello {{ first_name }}"
    built = client.post("/api/template/build", json={"model": model}, headers=H, base_url=HTTPS).get_json()["yaml"]
    assert "Hello {{ first_name }}" in built
    r = client.post("/api/preview", json={"template": {"model": model, "html": "", "text": ""}, "language": "en"},
                    headers=H, base_url=HTTPS)
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["subject"] == "Hello Jane"
    bad = client.post("/api/template/parse", json={"yaml": "a: [1"}, headers=H, base_url=HTTPS)
    assert bad.status_code == 400


def test_preview_works_before_the_sender_is_set_up():
    c = make_client({k: "" for k in ENV if k.startswith(("SMTP_", "FROM_", "SENDER_"))})
    assert login(c).status_code == 200
    r = c.post("/api/preview", json={}, headers=H, base_url=HTTPS)
    assert r.status_code == 200, r.get_json()
    data = r.get_json()
    assert data["placeholder_sender"] is True and "you@example.com" in data["headers"]["From"]
    # ... but nothing can be sent with the placeholder.
    assert c.post("/api/test", json={"to": "me@example.com"}, headers=H, base_url=HTTPS).status_code == 503


def test_sender_variables_keep_their_prefix_and_never_replace_contact_data():
    from polymail.sender import settings_from_env
    settings = settings_from_env({"FROM_EMAIL": "a@b.test", "SENDER_COMPANY": "Us Inc", "SENDER_PHONE": "+1 555"})
    assert settings.template_vars["sender_company"] == "Us Inc" and settings.template_vars["sender_phone"] == "+1 555"
    assert "company" not in settings.template_vars


def test_preview_keeps_the_template_language_order(client):
    r = client.post("/api/template/parse", json={"yaml": (TEMPLATES / "prospect_intro" / "template.yaml").read_text()},
                    headers=H, base_url=HTTPS)
    assert list(r.get_json()["model"]["translations"]) == ["en", "fr", "es", "de", "pt-BR", "ar"]
