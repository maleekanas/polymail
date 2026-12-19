# polymail: one multilingual template, many contact files, bulk sending

Write an email once, translate its text in one file, and each prospect gets it in their own
language, chosen automatically from their contact data.

```
contacts (CSV, TSV, TXT, XLS, XLSX, XLSM, ODS, XML, JSON, JSONL, VCF)
        │  columns matched in any language, addresses cleaned, duplicates merged
        ▼
language chosen per contact  ──►  one template (one design + translations)  ──►  SMTP, throttled, logged, resumable
  preferred language > country > (email domain) > default
```

There are two ways to use it: the **command line** below, or the **website** (a Flask app you
deploy to Vercel from GitHub, see [Web interface](#web-interface-github--vercel)). Both use the
same template, importers and sending rules.

## Setup

```powershell
pip install -r requirements-dev.txt           # runtime + tests + sample generator
Copy-Item config.example.yaml config.yaml     # fill in SMTP server and sender details
Copy-Item .env.example .env                   # SMTP password and unsubscribe secret
python samples/make_samples.py                # optional: sample contact files in every format
```

## Everyday use

```powershell
# 1. Check a contact file: columns found, rejected rows, which language each contact will get
python -m polymail inspect my_prospects.xlsx --template templates/prospect_intro --config config.yaml

# 2. Look at every language in a browser (opens preview/index.html)
python -m polymail preview --template templates/prospect_intro --contacts my_prospects.xlsx

# 3. Send yourself one email per language
python -m polymail test --template templates/prospect_intro --config config.yaml --to you@yourcompany.com

# 4. Dry run: writes every message as an .eml file to outbox/, sends nothing
python -m polymail send --template templates/prospect_intro --config config.yaml --contacts my_prospects.xlsx --dry-run

# 5. Send (asks you to type SEND). Several files can be combined; duplicates are merged.
python -m polymail send --template templates/prospect_intro --config config.yaml --contacts list1.csv list2.xml
```

Useful options: `--limit 50` (send in batches), `--only-lang fr de`, `--campaign q2-follow-up`,
`--sheet "EU Leads"` or `--sheet all`, `--delimiter ";"`, `--encoding cp1252`,
`inspect --export cleaned.csv` (the merged list with the language chosen for each contact).

## How the language is chosen

1. **Preferred-language column**, written any way: `fr`, `FR`, `fr_CA`, `fr-CA.UTF-8`, `fra`,
   `French`, `Français`, `Francés`, `العربية`, or a ranked list like `fr-CA,fr;q=0.9,en;q=0.5`
   (first one the template has wins).
   Regions fall back: `fr-CA` → `fr`; `pt` or `pt-PT` → `pt-BR` if that is the only Portuguese.
2. **Country column** (`FR`, `France`, `DEU`, `Brasil`...) when the language is blank.
3. **Email domain** (`x@firm.de` → German), off by default: `use_email_domain_for_language: true`.
4. **The template's default language** otherwise.

`inspect` and `send` show how many contacts get each language and why, before anything is sent.

## Contact files

Recognised column names (spelling, case, accents and spaces don't matter):

| Field | Examples |
|---|---|
| email | Email, E-mail Address, Mail, Courriel, Correo, E-Mail-Adresse |
| language | Language, Lang, Locale, Preferred Language, Langue, Idioma, Sprache |
| first_name / last_name | First Name, Given Name, Prénom, Nombre, Vorname / Last Name, Surname, Nom, Apellido, Nachname |
| full_name | Name, Full Name (split into first and last if those are missing) |
| company, country, title | Company, Organisation, Société, Empresa / Country, Pays, País / Job Title, Poste, Cargo |

- Every other column is available in the template by its name in lowercase without spaces or
  accents: `Industry` → `{{ industry }}`, `Code Postal` → `{{ codepostal }}`.
- Title rows above the header are skipped. A file with no header works if a column holds addresses.
- CSV delimiter (`,` `;` tab `|`) and encoding (UTF-8, UTF-16, Windows-1252) are detected.
- Excel: every sheet containing addresses is read, unless you pick one with `--sheet`.
  `.xls` files that are really HTML or XML exports are handled too.
- XML: any structure where each contact is one element; fields can be child elements, attributes
  or nested groups (`<address><country>`). Excel "XML Spreadsheet 2003" works.
- JSON: the first list of objects found, nested objects flattened. JSONL: one object per line.
- Addresses like `Ana <ana@x.com>`, `mailto:...` or with spaces are cleaned; invalid or empty
  ones are listed with file and row number and never emailed.

## The template

A template is a folder (see `templates/prospect_intro/`):

- `template.yaml`: default language, default values, and one block of strings per language.
- `layout.html.j2`: the one design, shared by every language. Uses `{{ t.subject }}`,
  `{{ t.body | paragraphs }}`, etc. `lang` and `dir` (`ltr`/`rtl`) are set per email, so
  Arabic, Hebrew, Persian and Urdu render right-to-left.
- `layout.txt.j2`: the plain-text part (made from the HTML if this file is missing).

To add a language, copy a block in `template.yaml`, change its key (`it`, `ja`, `zh-Hant`...)
and translate the values. A key missing from a language falls back to the default language,
and `inspect` lists such gaps. Strings can use any variable and Jinja logic:
`"{% if first_name %}Hi {{ first_name }},{% else %}Hello,{% endif %}"`. Contact data is
HTML-escaped; HTML written in a translation is kept.

### Design and starter templates

The built-in layout reads an optional `design:` block, so the look can change without touching HTML:

```yaml
design:
  theme: banner            # classic, banner, card or minimal
  brand_color: "#4f46e5"   # buttons, banner and links
  background_color: "#eef2ff"
  font: helvetica          # system, arial, helvetica, verdana, trebuchet, tahoma, georgia, times
  logo_url: https://yourcompany.com/logo.png
  header_image_url: ""     # https:// only
  button_style: pill       # rounded, pill, square or outline
  button_align: center     # left or center
  show_signature: true
```

Every value is checked (colours must be `#rrggbb`, images `https://`, sizes are kept in range),
and anything else falls back to the default. Two optional texts are used too: `headline` (a big
title) and `ps` (a line after the signature).

Starter templates, each in English, French, Spanish and German (the prospect introduction also
in Brazilian Portuguese and Arabic): `prospect_intro`, `product_announcement`, `event_invitation`
and `follow_up`. They all share the same `layout.html.j2` and `layout.txt.j2`; a test checks that
the copies stay identical.

## Sending safely

- **Resumable:** every result is written to `logs/<campaign>.csv` straight away. If a run stops
  (Ctrl+C, crash, lost connection), run the same command again: addresses already sent in this
  campaign are skipped. Use a new `--campaign` id to send to the same people again.
- **Throttled** to `rate_per_minute`. Temporary errors (4xx, dropped connection) are retried with
  back-off; permanent ones (5xx, unknown user) are logged and skipped; a rejected login stops the run.
- **Suppression list** (`suppression_file`): unsubscribed or bounced addresses, never emailed.
  Add to it when people unsubscribe.
- **Every message** has a plain-text part, `Content-Language`, `List-Unsubscribe` and one-click
  unsubscribe headers (Gmail and Yahoo require these for bulk senders), and a signed per-person
  unsubscribe link (`{token}`, an HMAC of the address keyed by `UNSUBSCRIBE_SECRET`).

Before a real campaign: authenticate your sending domain (SPF, DKIM, DMARC), stay within your
provider's sending limits, include your postal address, and make sure you have a lawful basis to
email each prospect (GDPR/ePrivacy in the EU, CASL in Canada, CAN-SPAM in the US). For large
volumes, use your provider's SMTP relay (SendGrid, Amazon SES, Mailgun, Postmark...) rather than a
personal mailbox: it is just a different `smtp:` block in `config.yaml`.

## Web interface (GitHub + Vercel)

The same tool as a password-protected website. Signed out, it shows a landing page with the sign-in
form. Signed in, a sidebar leads through the four steps:

- **Overview:** a checklist of what is done (sender, contacts, template, sending) and setup notes.
- **Sender:** From address and SMTP server, with presets for common providers.
- **Contacts:** drop files to import them; see the language plan and search the contacts.
- **Template studio:** start from a starter template; write each language side by side (missing
  texts fall back to the default language and are flagged); insert variables with one click;
  set the theme, colours, fonts, logo and button in the Design tab; or edit the files in the Code
  tab. The preview updates as you type, on desktop or mobile, in any language and for any
  imported contact, and you can send yourself a test. Templates can be exported and imported as
  files.
- **Send:** dry run, then send with a progress bar, pause/continue and a downloadable log.

Light and dark themes follow the system setting, or choose one in the sidebar.

```
browser (public/)                         Vercel function (app.py -> polymail/web.py)
  contacts, template, campaign log  ──►   import files · render · send one batch over SMTP
  kept in the browser                     stateless; settings and passwords from env variables
```

How it fits Vercel's limits:

- **Time:** a function runs for at most `maxDuration` seconds (60 in `vercel.json`). The browser
  sends contacts in small batches; each batch stops after about 45 seconds and the browser sends
  the rest in the next request. Keep the page open while a campaign runs.
- **Upload size:** a request body can be at most 4.5 MB. Import big lists in several files (CSV is
  the smallest format).
- **No disk:** the campaign log (who was sent) is kept in the browser. Download it after each run;
  "Load a previous log" restores it on another computer, and addresses marked `sent` are skipped.

### Deploy

1. **Put the code on GitHub.** Create an empty repository on github.com (private is best), then in
   this folder:

   ```powershell
   git remote add origin https://github.com/<you>/<repo>.git
   ```
   ```powershell
   git push -u origin main
   ```

2. **Import it in Vercel.** On vercel.com: *Add New → Project → Import* your repository. Vercel
   finds `app.py` and `requirements.txt` and deploys it as a Flask app. Nothing to build.

3. **Add environment variables** (*Project → Settings → Environment Variables*), from
   `.env.example`. Required: `APP_PASSWORD` (the site's sign-in password), `SECRET_KEY` and
   `UNSUBSCRIBE_SECRET` (two long random strings). Then *Deployments → Redeploy* so they take effect.
   The sender and SMTP server can be typed in the website (next step) or set here as
   `FROM_EMAIL`, `SMTP_HOST`, `SMTP_PORT`, `SMTP_SECURITY`, `SMTP_USERNAME`, `SMTP_PASSWORD`,
   `FROM_NAME`, `SENDER_ADDRESS`, `RATE_PER_MINUTE`.

4. **Optional: record unsubscribes automatically.** Add an Upstash Redis database from the Vercel
   Marketplace (*Storage → Create → Upstash for Redis*) and connect it to the project. Its
   `KV_REST_API_URL` and `KV_REST_API_TOKEN` variables are picked up: people who click
   "unsubscribe" are stored and never emailed again. Without it, each unsubscribe request is
   emailed to you (`UNSUBSCRIBE_NOTIFY_EMAIL`, or `REPLY_TO`, or `FROM_EMAIL`) and you paste the
   address into "Do not email".

5. Open the site, sign in with `APP_PASSWORD`, open **Sender settings**, pick your email provider
   and enter your From address and SMTP sign-in. **Test connection** signs in without sending;
   **Save** keeps the settings. Then send yourself a test email in step 3.

### Sender settings and email providers

The **Provider** list fills in the server, port and security and shows what each provider needs:

| Provider | Server | Port / security | Password |
|---|---|---|---|
| Gmail / Google Workspace | smtp.gmail.com | 587 STARTTLS | App password (needs 2-Step Verification) |
| Outlook.com / Hotmail | smtp-mail.outlook.com | 587 STARTTLS | password or app password, where Microsoft still allows it |
| Microsoft 365, password | smtp.office365.com | 587 STARTTLS | needs Authenticated SMTP on the mailbox |
| Microsoft 365, OAuth | smtp.office365.com | 587 STARTTLS | app registration with `SMTP.SendAsApp`: no password |
| Yahoo, iCloud, Zoho | preset | preset | app password |
| SendGrid, Brevo, Mailgun, Amazon SES, Postmark | preset | 587 STARTTLS | the service's SMTP key |
| Any other provider | you enter it | 587 STARTTLS or 465 SSL/TLS | |

- Settings typed in the website are encrypted with a key made from `SECRET_KEY` and remembered in
  that browser only (untick *Remember on this computer* to keep them for this tab). Changing
  `SECRET_KEY` makes them unreadable: the page then asks for them again.
- An empty field uses the environment variable with the same meaning. When you type an SMTP
  server, none of the server's SMTP variables are used with it, so a password stored in Vercel is
  never sent to a server typed in the browser.
- Gmail, Outlook and Microsoft 365 send only from the signed-in address or an alias added to it;
  the page warns when the From address is different.
- Microsoft is retiring password sign-in (basic authentication) for SMTP. If Microsoft 365 refuses
  the password, use **Microsoft 365 (OAuth)**: the steps are shown in the page. The same can be
  set in Vercel with `SMTP_AUTH=oauth2-microsoft`, `MS_TENANT_ID`, `MS_CLIENT_ID`, `MS_CLIENT_SECRET`.
- The public unsubscribe page cannot see a browser's settings. To record unsubscribes, connect a
  KV database (step 4) or also set the SMTP variables in Vercel.

Every push to GitHub redeploys the site. Each unsubscribe link is
`https://<your-site>/unsubscribe?...`. It is signed with `UNSUBSCRIBE_SECRET`, so keep that value
unchanged once you have sent emails. If you use a custom domain, set `PUBLIC_BASE_URL`.

Your SMTP provider must accept connections from Vercel. Most relays do: SendGrid, Amazon SES,
Mailgun, Postmark, Brevo, and Microsoft 365 / Google Workspace with an app password. Port 25 is
usually blocked, so use 587 (`starttls`) or 465 (`ssl`).

### Run the website on your computer

```powershell
pip install -r requirements-dev.txt
```
```powershell
$env:APP_PASSWORD = "dev"; $env:INSECURE_COOKIES = "1"; $env:FROM_EMAIL = "you@example.com"; flask --app app run --debug
```

Then open http://127.0.0.1:5000. Without `SMTP_HOST`, previews and dry runs still work.

### Security

- The password and session cookie (HttpOnly, Secure, SameSite=Lax) protect every `/api` route.
  Each call also needs an `X-Polymail` header, which a form on another site cannot send.
- SMTP credentials in Vercel's environment variables are never sent to the browser. Those typed in
  "Sender settings" are kept in the browser only as a token encrypted by the server (Fernet, key
  derived from `SECRET_KEY`), and the password is never shown again.
- Templates edited in the browser run in Jinja's sandbox. Uploaded XML is parsed with
  `defusedxml`. Contact data is shown with `textContent`, and email previews render in a sandboxed
  iframe.
- A wrong password waits one second before answering. For stronger protection, also turn on
  Vercel's *Deployment Protection* (Vercel Authentication or password) for the project.

## Tests

```powershell
python -m pytest -q
```
