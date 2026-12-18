from pathlib import Path

import pytest

from polymail.render import EmailTemplate, TemplateError, html_to_text

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def template(tmp_path):
    (tmp_path / "template.yaml").write_text("""
default_language: en
defaults: {product: Widget}
translations:
  en:
    subject: "Hello {{ company or 'there' }}"
    body: "Line one for {{ company }}.\\n\\nSecond <b>paragraph</b>."
    footer: "Bye"
  fr:
    subject: "Bonjour {{ company or 'à vous' }}"
    body: "Première ligne pour {{ company }}."
  ar:
    subject: "مرحبا"
    body: "نص"
    footer: "مع السلامة"
""", encoding="utf-8")
    (tmp_path / "layout.html.j2").write_text(
        '<html lang="{{ lang }}" dir="{{ dir }}"><body>{{ t.body | paragraphs }}<footer>{{ t.footer }}</footer>'
        '<i>{{ product }}</i></body></html>', encoding="utf-8")
    return EmailTemplate(tmp_path)


def test_missing_key_falls_back_to_default_language_and_is_reported(template):
    email = template.render({"company": "Lumière"}, template.choose_language("fr"))
    assert email.subject == "Bonjour Lumière"
    assert "<footer>Bye</footer>" in email.html
    assert any(p.startswith("fr:") and "footer" in p for p in template.check())


def test_contact_data_is_escaped_but_translation_html_is_kept(template):
    email = template.render({"company": "<script>x</script> & Co"}, template.choose_language("en"))
    assert "<script>" not in email.html
    assert "&lt;script&gt;" in email.html
    assert "<b>paragraph</b>" in email.html
    assert email.html.count("<p>") == 2
    assert "<p>" not in email.text and "<b>" not in email.text


def test_subject_is_single_line(template):
    email = template.render({"company": "Evil\r\nBcc: victim@example.com"}, template.choose_language("en"))
    assert "\n" not in email.subject and "\r" not in email.subject


def test_rtl_language_sets_direction(template):
    email = template.render({}, template.choose_language("Arabic"))
    assert 'dir="rtl"' in email.html and 'lang="ar"' in email.html


def test_defaults_used_when_contact_lacks_value(template):
    email = template.render({}, template.choose_language("en"))
    assert "<i>Widget</i>" in email.html
    assert email.subject == "Hello there"


def test_syntax_error_is_reported_with_location(tmp_path):
    (tmp_path / "template.yaml").write_text("translations:\n  en:\n    subject: '{{ oops'\n", encoding="utf-8")
    (tmp_path / "layout.html.j2").write_text("{{ t.subject }}", encoding="utf-8")
    template = EmailTemplate(tmp_path)
    assert any("en.subject" in p for p in template.check())
    with pytest.raises(TemplateError, match="en.subject"):
        template.render({}, template.choose_language("en"))


def test_html_to_text_keeps_links():
    text = html_to_text('<p>Hi</p><p><a href="https://x.example/a">Book</a></p><br>end')
    assert text == "Hi\n\nBook (https://x.example/a)\n\nend"


def test_bundled_template_renders_every_language():
    template = EmailTemplate(ROOT / "templates" / "prospect_intro")
    assert template.check() == []
    context = {"first_name": "Ana", "last_name": "Silva", "company": "Acme", "from_name": "Sam",
               "sender_company": "Us", "sender_address": "1 Road", "unsubscribe_url": "https://u.example/x"}
    for language in template.languages:
        email = template.render(context, template.choose_language(language))
        assert email.subject and "{{" not in email.html and "{%" not in email.text
        assert "Acme" in email.subject
        assert "https://u.example/x" in email.html and "https://u.example/x" in email.text
        assert f'lang="{language}"' in email.html
