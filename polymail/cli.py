"""Command line: inspect, preview, test, send.

    python -m polymail inspect samples/contacts.xlsx --template templates/prospect_intro
    python -m polymail preview --template templates/prospect_intro --contacts samples/contacts.csv
    python -m polymail test    --template templates/prospect_intro --config config.yaml --to me@mycompany.com
    python -m polymail send    --template templates/prospect_intro --config config.yaml --contacts a.csv b.xlsx --dry-run
    python -m polymail send    --template templates/prospect_intro --config config.yaml --contacts a.csv b.xlsx
"""
from __future__ import annotations

import argparse
import csv
import html
import sys
from collections import Counter, defaultdict
from pathlib import Path

from polymail.importers import Contact, ImportErrorWithHint, ImportResult, load_contacts, load_email_set
from polymail.render import EmailTemplate, TemplateError
from polymail.sender import (
    ConfigError,
    OutboxTransport,
    Settings,
    SmtpSettings,
    SmtpTransport,
    build_context,
    build_message,
    load_settings,
    read_sent,
    run_campaign,
)

SAMPLE_CONTACT = Contact(email="jane.doe@example.com", first_name="Jane", last_name="Doe",
                         company="Example Corp", title="Head of Operations", source="sample")


def _say(text: str = "") -> None:
    print(text, flush=True)


def _load(args) -> ImportResult:
    result = load_contacts(args.contacts, sheet=args.sheet, encoding=args.encoding, delimiter=args.delimiter)
    files = len(args.contacts)
    _say(f"Contacts: {len(result.contacts)} imported from {files} file{'s' * (files != 1)}, "
         f"{len(result.rejected)} rejected, {result.merged_duplicates} duplicate{'s' * (result.merged_duplicates != 1)} merged")
    return result


def _settings_or_preview(config: str | None) -> Settings:
    if config:
        return load_settings(config)
    if Path("config.yaml").is_file():
        return load_settings("config.yaml")
    return Settings(smtp=SmtpSettings(), from_email="you@yourcompany.com", from_name="Your Name",
                    campaign_id="preview", unsubscribe_url="https://yourcompany.com/unsubscribe?e={email}",
                    template_vars={"from_name": "Your Name", "from_email": "you@yourcompany.com",
                                   "sender_company": "Your Company", "sender_address": "1 Example Street, City, Country"})


def _language_plan(contacts: list[Contact], template: EmailTemplate) -> dict[str, Counter]:
    plan: dict[str, Counter] = defaultdict(Counter)
    for contact in contacts:
        choice = template.choose_language(contact.language, contact.country, contact.email)
        plan[choice.language][choice.reason] += 1
    return plan


def _print_plan(plan: dict[str, Counter], template: EmailTemplate) -> None:
    _say(f"\nLanguage plan (template '{template.name}', written in: {', '.join(template.languages)}):")
    for language in sorted(plan, key=lambda lang: -sum(plan[lang].values())):
        reasons = ", ".join(f"{reason}: {n}" for reason, n in plan[language].most_common())
        _say(f"  {language:<8}{sum(plan[language].values()):>6}   {reasons}")


# --------------------------------------------------------------------------- commands
def cmd_inspect(args) -> int:
    result = _load(args)
    for file_label, columns in result.columns.items():
        _say(f"\nColumns in {file_label}:")
        for original, target in columns.items():
            _say(f"  {original!r:<32} -> {target}")
    if result.rejected:
        _say(f"\nRejected rows ({len(result.rejected)}):")
        for item in result.rejected[: args.show_rejected]:
            _say(f"  {item.source}: {item.reason}")
        if len(result.rejected) > args.show_rejected:
            _say(f"  ... {len(result.rejected) - args.show_rejected} more (use --show-rejected N)")
    template = None
    if args.template:
        template = EmailTemplate(args.template, use_email_domain=args.guess_from_domain)
        _print_plan(_language_plan(result.contacts, template), template)
        problems = template.check()
        _say("\nTemplate checks: " + ("OK" if not problems else ""))
        for problem in problems:
            _say(f"  ! {problem}")
        known = {"email", "language", "first_name", "last_name", "full_name", "company", "country", "title",
                 "unsubscribe_url", "campaign_id", "from_name", "from_email", *template.defaults}
        for contact in result.contacts:
            known |= set(contact.extra)
        if args.config:
            known |= set(load_settings(args.config).template_vars)
        missing = sorted(template.variables_used() - known)
        if missing:
            _say("  ! variables the template uses that no contact file, config or template default provides: "
                 + ", ".join(missing) + ("" if args.config else "  (add --config config.yaml to count sender values)"))
    if args.export:
        with open(args.export, "w", newline="", encoding="utf-8-sig") as handle:
            writer = csv.writer(handle)
            writer.writerow(["email", "first_name", "last_name", "company", "country", "title",
                             "language_in_file", "language_chosen", "reason", "source"])
            for c in result.contacts:
                chosen = template.choose_language(c.language, c.country, c.email) if template else None
                writer.writerow([c.email, c.first_name, c.last_name, c.company, c.country, c.title, c.language,
                                 chosen.language if chosen else "", chosen.reason if chosen else "", c.source])
        _say(f"\nCleaned list written to {args.export}")
    return 0


def cmd_preview(args) -> int:
    settings = _settings_or_preview(args.config)
    template = EmailTemplate(args.template, use_email_domain=settings.use_email_domain_for_language)
    for problem in template.check():
        _say(f"  ! {problem}")
    examples: dict[str, Contact] = {}
    if args.contacts:
        for contact in _load(args).contacts:
            lang = template.choose_language(contact.language, contact.country, contact.email).language
            examples.setdefault(lang, contact)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    rows = []
    for language in template.languages:
        contact = examples.get(language, SAMPLE_CONTACT)
        choice = template.resolver.resolve(language)
        rendered = template.render(build_context(contact, settings, language), choice)
        safe = language.replace("/", "_")
        (out / f"{safe}.html").write_text(rendered.html, encoding="utf-8")
        (out / f"{safe}.txt").write_text(f"Subject: {rendered.subject}\n\n{rendered.text}", encoding="utf-8")
        rows.append((language, rendered.subject, contact.email, safe))
        _say(f"  {language:<8} {rendered.subject}")
    links = "\n".join(
        f'<tr><td><b>{html.escape(lang)}</b></td><td dir="auto">{html.escape(subject)}</td>'
        f'<td>{html.escape(email)}</td><td><a href="{safe}.html">HTML</a> · <a href="{safe}.txt">text</a></td></tr>'
        for lang, subject, email, safe in rows)
    frames = "\n".join(f'<h2>{html.escape(lang)}</h2><iframe src="{safe}.html" loading="lazy"></iframe>'
                       for lang, _, _, safe in rows)
    (out / "index.html").write_text(
        f"""<!doctype html><meta charset="utf-8"><title>{html.escape(template.name)} preview</title>
<style>body{{font:14px system-ui,sans-serif;margin:24px;color:#222}}table{{border-collapse:collapse}}
td,th{{border:1px solid #ddd;padding:6px 10px;text-align:start}}iframe{{width:680px;height:640px;border:1px solid #ccc}}</style>
<h1>{html.escape(template.name)}</h1><p>Default language: {html.escape(template.default_language)}</p>
<table><tr><th>Language</th><th>Subject</th><th>Example contact</th><th>Files</th></tr>{links}</table>{frames}""",
        encoding="utf-8")
    _say(f"\nPreview written to {out / 'index.html'}")
    return 0


def cmd_test(args) -> int:
    settings = load_settings(args.config)
    template = EmailTemplate(args.template)
    languages = args.lang or template.languages
    transport = OutboxTransport(settings.path(settings.outbox_dir) / "test") if args.dry_run else SmtpTransport(settings.smtp)
    try:
        for language in languages:
            contact = Contact(email=args.to, first_name=SAMPLE_CONTACT.first_name, last_name=SAMPLE_CONTACT.last_name,
                              company=SAMPLE_CONTACT.company, title=SAMPLE_CONTACT.title, language=language)
            choice = template.choose_language(language)
            context = build_context(contact, settings, choice.language)
            rendered = template.render(context, choice)
            msg = build_message(rendered, contact, settings, context["unsubscribe_url"])
            msg.replace_header("Subject", f"[TEST {choice.language}] {rendered.subject}")
            transport.send(msg)
            _say(f"  {choice.language:<8} {'written' if args.dry_run else 'sent'} to {args.to}")
    finally:
        transport.close()
    return 0


def cmd_send(args) -> int:
    settings = load_settings(args.config, campaign_id=args.campaign)
    template = EmailTemplate(args.template, use_email_domain=settings.use_email_domain_for_language)
    for problem in template.check():
        _say(f"  ! {problem}")
    if "{token}" in settings.unsubscribe_url and not settings.unsubscribe_secret:
        _say("  ! unsubscribe_url uses {token} but UNSUBSCRIBE_SECRET is not set (.env): links will have an empty token")
    if not settings.unsubscribe_url and not settings.unsubscribe_mailto:
        _say("  ! no unsubscribe_url or unsubscribe_mailto in config: bulk mail without one is often blocked and may be unlawful")
    result = _load(args)
    if result.rejected:
        _say(f"  ({len(result.rejected)} rejected rows will not be emailed; see 'inspect' for details)")
    suppressed = load_email_set(settings.suppression_file)
    sent_before = read_sent(settings.path(settings.log_file), settings.campaign_id)
    queue = [c for c in result.contacts if c.email.lower() not in suppressed and c.email.lower() not in sent_before]
    if args.only_lang:
        wanted = {lang.lower() for lang in args.only_lang}
        queue = [c for c in queue
                 if template.choose_language(c.language, c.country, c.email).language.lower() in wanted]
    if args.limit is not None:
        queue = queue[: args.limit]
    _print_plan(_language_plan(queue, template), template)
    skipped = len(result.contacts) - len(queue)
    _say(f"\nCampaign '{settings.campaign_id}': {len(queue)} to send"
         + (f" ({skipped} skipped: unsubscribed, already sent or filtered out)" if skipped else ""))
    if not queue:
        _say("Nothing to send.")
        return 0

    if args.dry_run:
        transport = OutboxTransport(settings.path(settings.outbox_dir))
        _say(f"Dry run: messages go to {transport.folder}, nothing is sent.\n")
    else:
        minutes = len(queue) / settings.rate_per_minute if settings.rate_per_minute else 0
        _say(f"From {settings.from_email} via {settings.smtp.host}:{settings.smtp.port}, "
             f"{settings.rate_per_minute:g}/min (about {minutes:.0f} min).")
        if not args.yes:
            answer = input(f"Type SEND to email {len(queue)} people: ").strip()
            if answer != "SEND":
                _say("Cancelled. Nothing was sent.")
                return 1
        transport = SmtpTransport(settings.smtp)

    total = len(queue)

    def progress(n: int, contact: Contact, language: str, status: str) -> None:
        _say(f"  [{n}/{total}] {language:<6} {contact.email:<40} {status}")

    summary = run_campaign(queue, template, settings, transport, on_progress=progress)
    _say("\nDone: " + ", ".join(f"{k} {v}" for k, v in summary.counts.most_common()))
    if summary.by_language:
        _say("By language: " + ", ".join(f"{k} {v}" for k, v in summary.by_language.most_common()))
    _say(f"Log: {summary.log_file}")
    if summary.outbox:
        _say(f"Messages: {summary.outbox}")
    if summary.stopped_reason:
        _say(f"STOPPED: {summary.stopped_reason}")
        return 2
    return 1 if summary.counts.get("failed") else 0


# --------------------------------------------------------------------------- parser
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="polymail", description=(
        "One multilingual email template, contacts from CSV/TSV/TXT/XLS/XLSX/XLSM/ODS/XML/JSON/JSONL/VCF, "
        "language chosen per contact, bulk sending over SMTP."))
    sub = parser.add_subparsers(dest="command", required=True)

    def file_options(p: argparse.ArgumentParser) -> None:
        p.add_argument("--sheet", help="spreadsheet sheet name or number (0 = first), or 'all'; "
                                       "default: every sheet that has email addresses")
        p.add_argument("--encoding", help="text file encoding (default: detect UTF-8 / Windows-1252)")
        p.add_argument("--delimiter", help="CSV delimiter (default: detect , ; tab |)")

    p = sub.add_parser("inspect", help="check contact files: columns found, rejects, language per contact")
    p.add_argument("contacts", nargs="+")
    p.add_argument("--template", help="also show which language each contact will get")
    p.add_argument("--config", help="config file, to check template variables")
    p.add_argument("--guess-from-domain", action="store_true", help="use .fr/.de email domains when no language")
    p.add_argument("--show-rejected", type=int, default=20)
    p.add_argument("--export", help="write the cleaned, merged list with chosen languages to this CSV")
    file_options(p)
    p.set_defaults(func=cmd_inspect)

    p = sub.add_parser("preview", help="render every language to HTML/text files to look at")
    p.add_argument("--template", required=True)
    p.add_argument("--contacts", nargs="*", default=[], help="use real contacts as examples")
    p.add_argument("--config", help="config file for sender details (default: config.yaml if present)")
    p.add_argument("--out", default="preview")
    file_options(p)
    p.set_defaults(func=cmd_preview)

    p = sub.add_parser("test", help="send one email per language to yourself")
    p.add_argument("--template", required=True)
    p.add_argument("--config", required=True)
    p.add_argument("--to", required=True, help="your own address")
    p.add_argument("--lang", nargs="*", help="only these languages")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_test)

    p = sub.add_parser("send", help="send the campaign (use --dry-run first)")
    p.add_argument("--template", required=True)
    p.add_argument("--config", required=True)
    p.add_argument("--contacts", nargs="+", required=True)
    p.add_argument("--campaign", help="campaign id (overrides config); the send log and resume use it")
    p.add_argument("--dry-run", action="store_true", help="write .eml files instead of sending")
    p.add_argument("--limit", type=int, help="send at most N emails this run")
    p.add_argument("--only-lang", nargs="*", help="send only to contacts who get these languages")
    p.add_argument("--yes", action="store_true", help="skip the confirmation prompt")
    file_options(p)
    p.set_defaults(func=cmd_send)
    return parser


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except (ImportErrorWithHint, TemplateError, ConfigError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
