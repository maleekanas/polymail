"""Work out which language to write to each prospect in.

The prospect's own preference always wins. The order is:

1. the preferred-language value, in any common form: ``fr``, ``FR``, ``fr_CA``,
   ``fr-CA.UTF-8``, ``fra``, ``French``, ``Français``, ``fr-CA,fr;q=0.9,en;q=0.5``
2. the prospect's country, if the file has one
3. the email domain's country code (``.de``, ``.fr``), only when enabled
4. the template's default language

A tag such as ``fr-CA`` falls back to ``fr``, and ``pt`` matches ``pt-BR`` when
that is the only Portuguese version the template has.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

RTL_LANGUAGES = {"ar", "he", "fa", "ur", "ps", "yi", "ckb", "dv", "sd", "ug"}


def _fold(value: str) -> str:
    """Lowercase, drop accents and everything that is not a letter or digit."""
    decomposed = unicodedata.normalize("NFKD", value)
    no_marks = "".join(c for c in decomposed if not unicodedata.combining(c))
    return "".join(c for c in no_marks.casefold() if c.isalnum())


_NAMES: dict[str, list[str]] = {
    "en": ["english", "anglais", "ingles", "englisch", "inglese", "engels", "angielski"],
    "fr": ["french", "francais", "frances", "franzosisch", "francese", "frans", "francuski"],
    "es": ["spanish", "espanol", "castellano", "espagnol", "spanisch", "spagnolo", "spaans"],
    "de": ["german", "deutsch", "allemand", "aleman", "tedesco", "duits", "niemiecki"],
    "pt": ["portuguese", "portugues", "portugais", "portugiesisch", "portoghese"],
    "pt-br": ["brazilianportuguese", "portuguesebrazil", "portuguesbrasileiro",
              "portuguesdobrasil", "portuguesbrasil", "brasileiro"],
    "pt-pt": ["europeanportuguese", "portugueseportugal", "portuguesdeportugal"],
    "it": ["italian", "italiano", "italien", "italienisch"],
    "nl": ["dutch", "nederlands", "flemish", "vlaams", "neerlandais"],
    "ar": ["arabic", "العربية", "عربي", "arabe", "arabisch"],
    "zh": ["chinese", "中文", "汉语", "漢語", "mandarin", "chinois"],
    "zh-hans": ["simplifiedchinese", "chinesesimplified", "简体中文"],
    "zh-hant": ["traditionalchinese", "chinesetraditional", "繁體中文"],
    "ja": ["japanese", "日本語", "japonais"],
    "ko": ["korean", "한국어", "coreen"],
    "ru": ["russian", "русский", "russe"],
    "uk": ["ukrainian", "українська"],
    "pl": ["polish", "polski", "polonais"],
    "tr": ["turkish", "turkce", "turc"],
    "he": ["hebrew", "עברית", "hebreu"],
    "fa": ["persian", "farsi", "فارسی"],
    "ur": ["urdu", "اردو"],
    "hi": ["hindi", "हिन्दी", "हिंदी"],
    "bn": ["bengali", "bangla", "বাংলা"],
    "sv": ["swedish", "svenska"],
    "no": ["norwegian", "norsk"],
    "da": ["danish", "dansk"],
    "fi": ["finnish", "suomi"],
    "el": ["greek", "ελληνικα"],
    "cs": ["czech", "cestina"],
    "ro": ["romanian", "romana"],
    "hu": ["hungarian", "magyar"],
    "vi": ["vietnamese", "tiengviet"],
    "th": ["thai", "ไทย"],
    "id": ["indonesian", "bahasaindonesia"],
    "ms": ["malay", "bahasamelayu"],
    "sw": ["swahili", "kiswahili"],
}
LANGUAGE_NAMES: dict[str, str] = {_fold(n): code for code, names in _NAMES.items() for n in names}

# ISO 639-2/3 codes people sometimes use instead of two-letter ones.
THREE_LETTER: dict[str, str] = {
    "eng": "en", "fra": "fr", "fre": "fr", "spa": "es", "deu": "de", "ger": "de",
    "por": "pt", "ita": "it", "nld": "nl", "dut": "nl", "ara": "ar", "zho": "zh",
    "chi": "zh", "jpn": "ja", "kor": "ko", "rus": "ru", "ukr": "uk", "pol": "pl",
    "tur": "tr", "heb": "he", "fas": "fa", "per": "fa", "urd": "ur", "hin": "hi",
    "swe": "sv", "nor": "no", "dan": "da", "fin": "fi", "ell": "el", "gre": "el",
    "ces": "cs", "cze": "cs", "ron": "ro", "rum": "ro", "hun": "hu", "vie": "vi",
    "tha": "th", "ind": "id", "msa": "ms", "may": "ms", "swa": "sw", "ben": "bn",
}

# Main business language per country. Used only when a contact has no language.
# Multilingual countries get their most widely used language; a language column
# always overrides this.
COUNTRY_LANGUAGE: dict[str, str] = {
    "US": "en", "GB": "en", "IE": "en", "AU": "en", "NZ": "en", "CA": "en", "ZA": "en",
    "IN": "en", "SG": "en", "NG": "en", "KE": "en", "PH": "en",
    "FR": "fr", "BE": "nl", "LU": "fr", "MC": "fr", "SN": "fr", "CI": "fr", "CM": "fr",
    "DZ": "ar", "TN": "ar", "MA": "ar",
    "DE": "de", "AT": "de", "CH": "de", "LI": "de",
    "ES": "es", "MX": "es", "AR": "es", "CO": "es", "CL": "es", "PE": "es", "VE": "es",
    "EC": "es", "UY": "es", "PY": "es", "BO": "es", "CR": "es", "PA": "es", "GT": "es",
    "DO": "es", "CU": "es", "HN": "es", "SV": "es", "NI": "es", "PR": "es",
    "PT": "pt-pt", "BR": "pt-br", "AO": "pt", "MZ": "pt",
    "IT": "it", "SM": "it", "NL": "nl",
    "SA": "ar", "AE": "ar", "EG": "ar", "QA": "ar", "KW": "ar", "BH": "ar", "OM": "ar",
    "JO": "ar", "LB": "ar", "IQ": "ar", "LY": "ar", "YE": "ar", "SY": "ar",
    "CN": "zh-hans", "TW": "zh-hant", "HK": "zh-hant", "JP": "ja", "KR": "ko",
    "RU": "ru", "UA": "uk", "PL": "pl", "TR": "tr", "IL": "he", "IR": "fa", "PK": "ur",
    "SE": "sv", "NO": "no", "DK": "da", "FI": "fi", "GR": "el", "CZ": "cs", "RO": "ro",
    "HU": "hu", "VN": "vi", "TH": "th", "ID": "id", "MY": "ms", "TZ": "sw", "BD": "bn",
}

COUNTRY_NAMES: dict[str, str] = {
    _fold(name): iso for iso, names in {
        "US": ["united states", "usa", "united states of america", "etats-unis", "estados unidos"],
        "GB": ["united kingdom", "uk", "great britain", "england", "scotland", "wales", "royaume-uni"],
        "FR": ["france"], "DE": ["germany", "deutschland", "allemagne", "alemania"],
        "ES": ["spain", "espana", "espagne"], "MX": ["mexico"], "AR": ["argentina"],
        "CO": ["colombia"], "CL": ["chile"], "PE": ["peru"], "BR": ["brazil", "brasil", "bresil"],
        "PT": ["portugal"], "IT": ["italy", "italia", "italie"], "NL": ["netherlands", "nederland", "holland", "pays-bas"],
        "BE": ["belgium", "belgique", "belgie"], "CH": ["switzerland", "suisse", "schweiz", "svizzera"],
        "AT": ["austria", "osterreich", "autriche"], "CA": ["canada"], "AU": ["australia"],
        "IE": ["ireland"], "IN": ["india"], "SA": ["saudi arabia", "ksa", "السعودية"],
        "AE": ["united arab emirates", "uae", "الإمارات"], "EG": ["egypt", "مصر"],
        "MA": ["morocco", "maroc", "المغرب"], "DZ": ["algeria", "algerie", "الجزائر"],
        "TN": ["tunisia", "tunisie", "تونس"], "QA": ["qatar"], "KW": ["kuwait"], "JO": ["jordan"],
        "LB": ["lebanon", "liban"], "CN": ["china", "中国"], "TW": ["taiwan"], "HK": ["hong kong"],
        "JP": ["japan", "日本"], "KR": ["south korea", "korea", "한국"], "RU": ["russia", "россия"],
        "UA": ["ukraine"], "PL": ["poland", "polska"], "TR": ["turkey", "turkiye"], "IL": ["israel"],
        "SE": ["sweden", "sverige"], "NO": ["norway", "norge"], "DK": ["denmark", "danmark"],
        "FI": ["finland", "suomi"], "GR": ["greece"], "SN": ["senegal"], "CI": ["ivory coast", "cote d'ivoire"],
        "LU": ["luxembourg"], "ZA": ["south africa"], "NZ": ["new zealand"], "SG": ["singapore"],
    }.items() for name in names
}
COUNTRY_ISO3: dict[str, str] = {
    "USA": "US", "GBR": "GB", "FRA": "FR", "DEU": "DE", "ESP": "ES", "MEX": "MX", "BRA": "BR",
    "PRT": "PT", "ITA": "IT", "NLD": "NL", "BEL": "BE", "CHE": "CH", "AUT": "AT", "CAN": "CA",
    "SAU": "SA", "ARE": "AE", "EGY": "EG", "MAR": "MA", "CHN": "CN", "JPN": "JP", "KOR": "KR",
    "RUS": "RU", "POL": "PL", "TUR": "TR", "ARG": "AR", "COL": "CO", "CHL": "CL", "IND": "IN",
}
_TLD_TO_COUNTRY = {"uk": "GB"}
_TAG_RE = re.compile(r"^[a-z]{2,3}(-[a-z0-9]{2,8})*$")


def normalize_language(value: object) -> str | None:
    """Return one lowercase BCP 47-style tag (``fr``, ``pt-br``) or None."""
    if value is None:
        return None
    text = str(value).strip()
    if not text or text.lower() in {"nan", "none", "null", "n/a", "-"}:
        return None
    # POSIX locales: fr_CA.UTF-8@euro
    tag = re.split(r"[.@]", text, maxsplit=1)[0].replace("_", "-").lower()
    if _TAG_RE.match(tag):
        primary, *rest = tag.split("-")
        primary = THREE_LETTER.get(primary, primary)
        if len(primary) == 3 and primary not in THREE_LETTER.values():
            # A three-letter word that is not a code may be a name ("ger" handled above).
            named = LANGUAGE_NAMES.get(_fold(text))
            if named:
                return named
        return "-".join([primary, *rest])
    folded = _fold(text)
    if folded in LANGUAGE_NAMES:
        return LANGUAGE_NAMES[folded]
    # "Portuguese (Brazil)", "French - Canada": try the first word.
    first = re.split(r"[\s(\-/,]+", text.strip(), maxsplit=1)[0]
    return LANGUAGE_NAMES.get(_fold(first))


def parse_preferences(value: object) -> list[str]:
    """Split ``"fr-CA, fr;q=0.8, en;q=0.5"`` or ``"fr / en"`` into tags, best first."""
    if value is None:
        return []
    text = str(value).strip()
    if not text:
        return []
    single = normalize_language(text)
    if single:
        return [single]
    weighted: list[tuple[float, int, str]] = []
    for index, part in enumerate(re.split(r"[,|/]|;(?!\s*q=)", text)):
        part = part.strip()
        if not part:
            continue
        quality = 1.0
        match = re.search(r";\s*q=([0-9.]+)", part)
        if match:
            try:
                quality = float(match.group(1))
            except ValueError:
                quality = 0.0
            part = part[: match.start()].strip()
        tag = normalize_language(part)
        if tag and quality > 0:
            weighted.append((-quality, index, tag))
    seen: list[str] = []
    for _, _, tag in sorted(weighted):
        if tag not in seen:
            seen.append(tag)
    return seen


def normalize_country(value: object) -> str | None:
    """Return an ISO 3166 alpha-2 code or None."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if len(text) == 2 and text.isalpha():
        return text.upper()
    if len(text) == 3 and text.isalpha() and text.upper() in COUNTRY_ISO3:
        return COUNTRY_ISO3[text.upper()]
    return COUNTRY_NAMES.get(_fold(text))


def is_rtl(language: str) -> bool:
    return language.split("-")[0].lower() in RTL_LANGUAGES


@dataclass(frozen=True)
class LanguageChoice:
    language: str  # key exactly as written in the template, e.g. "pt-BR"
    reason: str    # why it was chosen, for reports
    requested: str | None = None  # what the contact asked for, if anything

    @property
    def direction(self) -> str:
        return "rtl" if is_rtl(self.language) else "ltr"


class LanguageResolver:
    """Pick, for each contact, one of the languages a template is written in."""

    def __init__(self, available: list[str], default: str, use_email_domain: bool = False):
        if not available:
            raise ValueError("The template has no languages.")
        self._by_tag = {lang.lower().replace("_", "-"): lang for lang in available}
        default_tag = default.lower().replace("_", "-")
        if default_tag not in self._by_tag:
            raise ValueError(f"Default language {default!r} has no translation in the template.")
        self.default = self._by_tag[default_tag]
        self.use_email_domain = use_email_domain

    def _match(self, tag: str) -> str | None:
        parts = tag.split("-")
        for size in range(len(parts), 0, -1):
            candidate = "-".join(parts[:size])
            if candidate in self._by_tag:
                return self._by_tag[candidate]
        # "pt" asked, only "pt-br" written: use the regional version.
        base = parts[0]
        for written, original in sorted(self._by_tag.items()):
            if written.split("-")[0] == base:
                return original
        return None

    def resolve(self, preferred: object = None, country: object = None, email: str | None = None) -> LanguageChoice:
        requested = str(preferred).strip() if preferred not in (None, "") else None
        for tag in parse_preferences(preferred):
            found = self._match(tag)
            if found:
                exact = found.lower() == tag
                return LanguageChoice(found, "preferred language" if exact else f"preferred language ({tag} -> {found})", requested)
        iso = normalize_country(country)
        if iso and iso in COUNTRY_LANGUAGE:
            found = self._match(COUNTRY_LANGUAGE[iso])
            if found:
                return LanguageChoice(found, f"country {iso}", requested)
        if self.use_email_domain and email and "@" in email:
            tld = email.rsplit(".", 1)[-1].lower()
            iso = _TLD_TO_COUNTRY.get(tld, tld.upper())
            if len(tld) == 2 and iso in COUNTRY_LANGUAGE:
                found = self._match(COUNTRY_LANGUAGE[iso])
                if found:
                    return LanguageChoice(found, f"email domain .{tld}", requested)
        reason = "default (no language given)" if requested is None else f"default ({requested!r} not translated)"
        return LanguageChoice(self.default, reason, requested)
