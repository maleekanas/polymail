import pytest

from polymail.language import LanguageResolver, normalize_country, normalize_language, parse_preferences


@pytest.mark.parametrize("value, expected", [
    ("fr", "fr"), ("FR", "fr"), ("fr_CA", "fr-ca"), ("fr-CA.UTF-8", "fr-ca"), ("pt-BR", "pt-br"),
    ("fra", "fr"), ("deu", "de"), ("ger", "de"), ("French", "fr"), ("Français", "fr"), ("francais", "fr"),
    ("Deutsch", "de"), ("Español", "es"), ("Portuguese (Brazil)", "pt-br"), ("Brazilian Portuguese", "pt-br"),
    ("العربية", "ar"), ("Arabic", "ar"), ("日本語", "ja"), ("zh-Hant-TW", "zh-hant-tw"),
    ("", None), (None, None), ("n/a", None), ("Klingon", None),
])
def test_normalize_language(value, expected):
    assert normalize_language(value) == expected


def test_weighted_preferences_are_ordered_by_quality():
    assert parse_preferences("fr-CA,fr;q=0.9,en;q=0.5") == ["fr-ca", "fr", "en"]
    assert parse_preferences("en;q=0.2, de") == ["de", "en"]
    assert parse_preferences("it / fr") == ["it", "fr"]
    assert parse_preferences("de;q=0, fr") == ["fr"]


@pytest.mark.parametrize("value, expected", [
    ("FR", "FR"), ("fr", "FR"), ("France", "FR"), ("DEU", "DE"), ("Deutschland", "DE"),
    ("United States", "US"), ("Brasil", "BR"), ("المغرب", "MA"), ("Atlantis", None),
])
def test_normalize_country(value, expected):
    assert normalize_country(value) == expected


@pytest.fixture
def resolver():
    return LanguageResolver(["en", "fr", "pt-BR", "ar"], "en")


def test_exact_and_regional_fallbacks(resolver):
    assert resolver.resolve("fr").language == "fr"
    assert resolver.resolve("fr-CA").language == "fr"        # region -> base
    assert resolver.resolve("pt").language == "pt-BR"        # base -> only regional version written
    assert resolver.resolve("pt-PT").language == "pt-BR"     # other region of a written language
    assert resolver.resolve("Português").language == "pt-BR"


def test_second_preference_used_when_first_not_translated(resolver):
    assert resolver.resolve("it, fr").language == "fr"


def test_untranslated_language_gets_default_with_reason(resolver):
    choice = resolver.resolve("Italian")
    assert choice.language == "en"
    assert "not translated" in choice.reason


def test_country_used_only_when_no_language(resolver):
    assert resolver.resolve(None, country="Brazil").language == "pt-BR"
    assert resolver.resolve("en", country="Brazil").language == "en"
    assert resolver.resolve("", country="Saudi Arabia").reason == "country SA"


def test_email_domain_only_when_enabled():
    off = LanguageResolver(["en", "fr"], "en")
    on = LanguageResolver(["en", "fr"], "en", use_email_domain=True)
    assert off.resolve(email="x@firm.fr").language == "en"
    assert on.resolve(email="x@firm.fr").language == "fr"
    assert on.resolve(email="x@firm.com").language == "en"


def test_direction(resolver):
    assert resolver.resolve("ar").direction == "rtl"
    assert resolver.resolve("fr").direction == "ltr"


def test_default_must_exist():
    with pytest.raises(ValueError):
        LanguageResolver(["fr"], "en")
