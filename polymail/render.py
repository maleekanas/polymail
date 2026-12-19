"""One template, every language.

A template is a folder with:

* ``template.yaml``: the template's name, its default language, default values
  for variables, and one block of translated strings per language;
* ``layout.html.j2``: the single HTML design shared by every language;
* ``layout.txt.j2`` (optional): the plain-text part. Without it, the text part
  is made from the HTML.

The layout uses ``t.<key>`` for translated strings and ``{{ variable }}`` for
contact data. Translated strings can use contact data too:
``greeting: "Bonjour {{ first_name }},"``. Any key missing in a language falls
back to the default language, so a half-finished translation never sends a blank.
"""
from __future__ import annotations

import html as html_lib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from jinja2 import DictLoader, TemplateSyntaxError, meta
from jinja2.exceptions import SecurityError, UndefinedError
from jinja2.sandbox import SandboxedEnvironment
from markupsafe import Markup, escape

from polymail.language import LanguageChoice, LanguageResolver, is_rtl

REQUIRED_KEYS = ("subject",)

# ---------------------------------------------------------------------------- design
# The look of the built-in "studio" layout, set in template.yaml under `design:` (or in the
# web editor's Design panel). Every value is checked before it reaches the HTML, so a
# template edited in the browser cannot break out of a style attribute.
FONTS = {
    "system": "-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif",
    "arial": "Arial,Helvetica,sans-serif",
    "helvetica": "'Helvetica Neue',Helvetica,Arial,sans-serif",
    "verdana": "Verdana,Geneva,sans-serif",
    "trebuchet": "'Trebuchet MS',Tahoma,sans-serif",
    "tahoma": "Tahoma,Geneva,sans-serif",
    "georgia": "Georgia,'Times New Roman',serif",
    "times": "'Times New Roman',Times,serif",
}
THEMES = ("classic", "banner", "card", "minimal")
BUTTON_STYLES = ("rounded", "pill", "square", "outline")
DESIGN_DEFAULTS: dict[str, Any] = {
    "theme": "classic",
    "brand_color": "#2563eb",
    "background_color": "#f4f5f7",
    "surface_color": "#ffffff",
    "text_color": "#1f2933",
    "muted_color": "#6b7280",
    "font": "system",
    "font_size": 16,
    "logo_url": "",
    "logo_width": 140,
    "header_image_url": "",
    "button_style": "rounded",
    "button_align": "left",
    "content_width": 600,
    "corner_radius": 10,
    "show_signature": True,
}
_COLOR = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")
_URL = re.compile(r"^https://[^\s\"'<>()\\]{1,2000}$")


def _luminance(color: str) -> float:
    value = color.lstrip("#")
    if len(value) == 3:
        value = "".join(ch * 2 for ch in value)
    channels = []
    for i in (0, 2, 4):
        c = int(value[i:i + 2], 16) / 255
        channels.append(c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4)
    return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]


def clean_design(raw: Any) -> dict[str, Any]:
    """The design block with defaults filled in and every unsafe value replaced by its default."""
    raw = raw if isinstance(raw, dict) else {}
    design = dict(DESIGN_DEFAULTS)
    for key, default in DESIGN_DEFAULTS.items():
        value = raw.get(key)
        if value is None or value == "":
            continue
        if key.endswith("_color"):
            if isinstance(value, str) and _COLOR.match(value.strip()):
                design[key] = value.strip().lower()
        elif key.endswith("_url"):
            if isinstance(value, str) and _URL.match(value.strip()):
                design[key] = value.strip()
        elif isinstance(default, bool):
            design[key] = value if isinstance(value, bool) else str(value).lower() in {"1", "true", "yes", "on"}
        elif isinstance(default, int):
            try:
                number = int(float(value))
            except (TypeError, ValueError):
                continue
            low, high = {"font_size": (12, 22), "logo_width": (40, 320), "content_width": (480, 720),
                         "corner_radius": (0, 28)}[key]
            design[key] = max(low, min(high, number))
        else:
            allowed = {"theme": THEMES, "button_style": BUTTON_STYLES, "font": tuple(FONTS),
                       "button_align": ("left", "center")}[key]
            if str(value).lower() in allowed:
                design[key] = str(value).lower()
    design["font_stack"] = FONTS[design["font"]]
    # White or near-black text on the brand color, whichever reads better.
    design["on_brand_color"] = "#ffffff" if _luminance(design["brand_color"]) < 0.45 else "#111827"
    design["button_radius"] = {"pill": 999, "square": 0}.get(design["button_style"], 6)
    return design


class TemplateError(Exception):
    """The template folder has a problem; the message says what."""


def _load_spec(spec_text: str) -> dict:
    try:
        spec = yaml.safe_load(spec_text or "") or {}
    except yaml.YAMLError as exc:
        raise TemplateError(f"template.yaml: {exc}") from exc
    if not isinstance(spec, dict):
        raise TemplateError("template.yaml must be a mapping (name:, translations:, ...).")
    return spec


def html_to_text(markup: str) -> str:
    """Readable plain text from HTML, keeping link targets."""
    text = re.sub(r"(?is)<(script|style|head|title)\b.*?</\1>", "", str(markup))
    text = re.sub(r"(?is)<!--.*?-->", "", text)

    def link(match: re.Match) -> str:
        href, label = match.group(1), re.sub(r"<[^>]+>", "", match.group(2)).strip()
        if not label or label == href or href.startswith(("mailto:", "#")):
            return label or href
        return f"{label} ({href})"

    text = re.sub(r"(?is)<a\s[^>]*?href=[\"']([^\"']+)[\"'][^>]*>(.*?)</a>", link, text)
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?i)<li[^>]*>", "\n- ", text)
    text = re.sub(r"(?i)</(p|div|h[1-6]|tr|table|ul|ol|blockquote)>", "\n\n", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = html_lib.unescape(text).replace(" ", " ")
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def paragraphs(value: Any, style: str = "") -> Markup:
    """Blank line -> new paragraph, single line break -> <br>. Escapes plain strings."""
    safe = value if isinstance(value, Markup) else escape(value)
    attr = Markup(' style="{}"').format(style) if style else Markup("")
    blocks = [b.strip() for b in re.split(r"\n\s*\n", str(safe)) if b.strip()]
    return Markup("\n").join(Markup("<p{}>{}</p>").format(attr, Markup(b.replace("\n", "<br>\n"))) for b in blocks)


def one_line(value: Any) -> str:
    """Header-safe text: no tags, no line breaks."""
    return re.sub(r"\s+", " ", html_to_text(str(value))).strip()


@dataclass
class RenderedEmail:
    subject: str
    preheader: str
    html: str
    text: str
    choice: LanguageChoice

    @property
    def language(self) -> str:
        return self.choice.language


class EmailTemplate:
    """Load from a folder with ``EmailTemplate(folder)``, or from text with :meth:`from_strings`.

    Templates run in Jinja's sandbox: the web version lets signed-in users edit
    them in the browser, and a template must never reach Python internals.
    """

    def __init__(self, folder: str | Path, *, use_email_domain: bool = False):
        self.folder = Path(folder)
        spec_path = self.folder / "template.yaml"
        if not spec_path.is_file():
            raise TemplateError(f"{spec_path} not found. A template folder needs template.yaml and layout.html.j2.")
        spec_text = spec_path.read_text(encoding="utf-8")
        layouts = {p.name: p.read_text(encoding="utf-8") for p in self.folder.glob("*.j2")}
        self._setup(spec_text, layouts, self.folder.name, use_email_domain)

    @classmethod
    def from_strings(cls, spec_yaml: str, html_layout: str, text_layout: str | None = None, *,
                     use_email_domain: bool = False, name: str = "template") -> "EmailTemplate":
        """A template whose template.yaml and layouts are given as text (the web editor)."""
        self = cls.__new__(cls)
        self.folder = None
        spec = _load_spec(spec_yaml)
        html_name = str(spec.get("html_layout", "layout.html.j2"))
        text_name = str(spec.get("text_layout", "layout.txt.j2"))
        layouts = {html_name: html_layout or ""}
        if text_layout and text_layout.strip():
            layouts[text_name] = text_layout
        self._setup(spec_yaml, layouts, name, use_email_domain)
        return self

    def _setup(self, spec_text: str, layouts: dict[str, str], fallback_name: str, use_email_domain: bool) -> None:
        spec = _load_spec(spec_text)
        translations = spec.get("translations") or {}
        if not isinstance(translations, dict) or not translations:
            raise TemplateError("template.yaml needs a 'translations:' block with at least one language.")
        for lang, strings in translations.items():
            if strings is not None and not isinstance(strings, dict):
                raise TemplateError(f"translations.{lang} must be a block of key: text lines.")
        self.name: str = str(spec.get("name") or fallback_name)
        self.translations: dict[str, dict[str, str]] = {
            str(lang): {str(k): "" if v is None else str(v) for k, v in (strings or {}).items()}
            for lang, strings in translations.items()
        }
        self.default_language: str = str(spec.get("default_language") or next(iter(self.translations)))
        defaults = spec.get("defaults") or {}
        if not isinstance(defaults, dict):
            raise TemplateError("template.yaml 'defaults:' must be a block of name: value lines.")
        self.defaults: dict[str, Any] = dict(defaults)
        self.design: dict[str, Any] = clean_design(spec.get("design"))
        self.resolver = LanguageResolver(list(self.translations), self.default_language, use_email_domain)
        self.default_language = self.resolver.default

        self._layout_sources = dict(layouts)
        loader = DictLoader(self._layout_sources)
        self.html_env = SandboxedEnvironment(loader=loader, autoescape=True, keep_trailing_newline=True)
        self.text_env = SandboxedEnvironment(loader=loader, autoescape=False, keep_trailing_newline=True)
        for env in (self.html_env, self.text_env):
            env.filters["paragraphs"] = paragraphs
            env.filters["text"] = html_to_text
        html_name = str(spec.get("html_layout", "layout.html.j2"))
        text_name = str(spec.get("text_layout", "layout.txt.j2"))
        if not layouts.get(html_name, "").strip():
            where = self.folder / html_name if self.folder else html_name
            raise TemplateError(f"{where} not found or empty.")
        try:
            self.html_layout = self.html_env.get_template(html_name)
            self.text_layout = self.text_env.get_template(text_name) if layouts.get(text_name, "").strip() else None
        except TemplateSyntaxError as exc:
            raise TemplateError(f"{exc.filename or exc.name or html_name} line {exc.lineno}: {exc.message}") from exc
        self._html_cache: dict[tuple[str, str], Any] = {}
        self._text_cache: dict[tuple[str, str], Any] = {}

    @property
    def languages(self) -> list[str]:
        return list(self.translations)

    def strings_for(self, language: str) -> dict[str, str]:
        return {**self.translations[self.default_language], **self.translations[language]}

    def _compiled(self, env: Environment, cache: dict, language: str, key: str, source: str):
        compiled = cache.get((language, key))
        if compiled is None:
            try:
                compiled = env.from_string(source)
            except TemplateSyntaxError as exc:
                raise TemplateError(f"translations.{language}.{key} line {exc.lineno}: {exc.message}") from exc
            cache[(language, key)] = compiled
        return compiled

    def check(self) -> list[str]:
        """Problems that would make some language's email wrong or incomplete."""
        problems: list[str] = []
        base_keys = set(self.translations[self.default_language])
        for key in REQUIRED_KEYS:
            if key not in base_keys:
                problems.append(f"default language {self.default_language!r} has no {key!r}")
        for language, strings in self.translations.items():
            missing = sorted(base_keys - set(strings))
            if missing:
                problems.append(f"{language}: not translated, uses {self.default_language} text for: {', '.join(missing)}")
            extra = sorted(set(strings) - base_keys)
            if extra:
                problems.append(f"{language}: keys missing from {self.default_language}: {', '.join(extra)}")
            for key, source in strings.items():
                try:
                    self.html_env.parse(source)
                except TemplateSyntaxError as exc:
                    problems.append(f"{language}.{key} line {exc.lineno}: {exc.message}")
        return problems

    def variables_used(self) -> set[str]:
        """Names the template reads from contact data or configuration."""
        names: set[str] = set()
        sources = [s for strings in self.translations.values() for s in strings.values()]
        sources.extend(self._layout_sources.values())
        for source in sources:
            try:
                names |= meta.find_undeclared_variables(self.html_env.parse(source))
            except TemplateSyntaxError:
                pass
        return names - {"t", "lang", "dir", "language_choice", "subject", "preheader", "design"}

    def choose_language(self, preferred: object = None, country: object = None, email: str | None = None) -> LanguageChoice:
        return self.resolver.resolve(preferred, country, email)

    def render(self, context: dict[str, Any], choice: LanguageChoice) -> RenderedEmail:
        try:
            return self._render(context, choice)
        except SecurityError as exc:
            raise TemplateError(f"{choice.language}: not allowed in a template ({exc})") from exc
        except (UndefinedError, TypeError, ValueError, ArithmeticError) as exc:
            raise TemplateError(f"{choice.language}: {type(exc).__name__}: {exc}") from exc

    def _render(self, context: dict[str, Any], choice: LanguageChoice) -> RenderedEmail:
        language = choice.language
        ctx = {**self.defaults, **{k: v for k, v in context.items() if v is not None}}
        ctx.update(lang=language, dir="rtl" if is_rtl(language) else "ltr", language_choice=choice,
                   design=self.design)
        strings = self.strings_for(language)

        html_strings: dict[str, Markup] = {}
        text_strings: dict[str, str] = {}
        for key, source in strings.items():
            html_value = self._compiled(self.html_env, self._html_cache, language, key, source).render(ctx)
            html_strings[key] = Markup(html_value)
            text_strings[key] = html_to_text(
                self._compiled(self.text_env, self._text_cache, language, key, source).render(ctx))

        subject = one_line(text_strings.get("subject", ""))
        preheader = one_line(text_strings.get("preheader", ""))
        if not subject:
            raise TemplateError(f"Subject for {language} is empty.")
        html_out = self.html_layout.render({**ctx, "t": html_strings, "subject": subject, "preheader": preheader})
        if self.text_layout is not None:
            text_out = self.text_layout.render({**ctx, "t": text_strings, "subject": subject, "preheader": preheader})
            text_out = re.sub(r"\n{3,}", "\n\n", text_out).strip() + "\n"
        else:
            text_out = html_to_text(html_out) + "\n"
        return RenderedEmail(subject=subject, preheader=preheader, html=html_out, text=text_out, choice=choice)


# ---------------------------------------------------------------------------- studio model
# The browser's template studio edits a plain JSON model of template.yaml; these two
# functions turn one into the other. Keys the studio does not know are kept in "extra".
MODEL_KEYS = ("name", "description", "default_language", "defaults", "design", "translations")


def spec_to_model(spec_text: str) -> dict[str, Any]:
    """template.yaml text -> the studio's model. Raises TemplateError if the YAML is broken."""
    spec = _load_spec(spec_text)
    translations = spec.get("translations") if isinstance(spec.get("translations"), dict) else {}
    design = clean_design(spec.get("design"))
    return {
        "name": str(spec.get("name") or ""),
        "description": str(spec.get("description") or ""),
        "default_language": str(spec.get("default_language") or next(iter(translations), "en")),
        "defaults": {str(k): "" if v is None else v for k, v in (spec.get("defaults") or {}).items()}
        if isinstance(spec.get("defaults"), dict) else {},
        "design": {k: design[k] for k in DESIGN_DEFAULTS},
        "has_design": isinstance(spec.get("design"), dict),
        "translations": {str(lang): {str(k): "" if v is None else str(v) for k, v in (strings or {}).items()}
                         for lang, strings in translations.items() if strings is None or isinstance(strings, dict)},
        "extra": {str(k): v for k, v in spec.items() if k not in MODEL_KEYS},
    }


class _StudioDumper(yaml.SafeDumper):
    pass


def _str_presenter(dumper: yaml.SafeDumper, value: str) -> Any:
    style = "|" if "\n" in value and not value[:1].isspace() else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style=style)


_StudioDumper.add_representer(str, _str_presenter)

_YAML_HEADER = """\
# Made in the polymail template studio. One template, every language:
# each block under `translations` is one language and uses the same keys; a key missing
# from a language falls back to the default language. Strings can use contact columns
# ({{ first_name }}, {{ company }}, any column of your file) and sender values ({{ from_name }}).
"""


def model_to_yaml(model: Any) -> str:
    """The studio's model -> template.yaml text. Raises TemplateError when the model is unusable."""
    if not isinstance(model, dict):
        raise TemplateError("The template model must be an object.")
    translations = model.get("translations")
    if not isinstance(translations, dict) or not translations:
        raise TemplateError("The template needs at least one language.")
    spec: dict[str, Any] = {}
    if str(model.get("name") or "").strip():
        spec["name"] = str(model["name"]).strip()
    if str(model.get("description") or "").strip():
        spec["description"] = str(model["description"]).strip()
    default = str(model.get("default_language") or next(iter(translations)))
    if default not in translations:
        raise TemplateError(f"The default language {default!r} has no translation.")
    spec["default_language"] = default
    extra = model.get("extra") if isinstance(model.get("extra"), dict) else {}
    spec.update({str(k): v for k, v in extra.items() if k not in MODEL_KEYS})
    defaults = model.get("defaults") if isinstance(model.get("defaults"), dict) else {}
    clean_defaults = {}
    for key, value in defaults.items():
        key = str(key).strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise TemplateError(f"Default value name {key!r}: use letters, digits and _ only, not starting with a digit.")
        clean_defaults[key] = value if isinstance(value, (int, float, bool)) else str(value if value is not None else "")
    if clean_defaults:
        spec["defaults"] = clean_defaults
    if model.get("design") is not None:
        design = clean_design(model.get("design"))
        spec["design"] = {k: design[k] for k in DESIGN_DEFAULTS}
    spec["translations"] = {}
    for lang, strings in translations.items():
        if not isinstance(strings, dict):
            raise TemplateError(f"translations.{lang} must be an object of key: text.")
        block = {}
        for key, value in strings.items():
            key = str(key).strip()
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
                raise TemplateError(f"Text name {key!r}: use letters, digits and _ only, not starting with a digit.")
            text = "" if value is None else str(value).replace("\r\n", "\n")
            block[key] = text
        spec["translations"][str(lang)] = block
    text = yaml.dump(spec, Dumper=_StudioDumper, allow_unicode=True, sort_keys=False, width=100000,
                     default_flow_style=False)
    return _YAML_HEADER + "\n" + text
