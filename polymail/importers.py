"""Load contact lists from CSV, TSV, TXT, XLS, XLSX, XLSM, ODS, XML, JSON, JSONL and VCF.

Every format ends up as the same list of :class:`Contact` objects:

* column names are matched in many languages and spellings ("E-mail Address",
  "Courriel", "Preferred Language", "Langue", "Idioma", "Prénom", ...);
* title rows above the header are skipped, and a file with no header at all
  works as long as one column holds email addresses;
* addresses are cleaned (``"Ana <ana@x.com>"``, ``mailto:``, spaces) and checked;
* duplicates across all files are merged, the first row wins and later rows only
  fill its blank fields;
* every rejected row is reported with its file, row number and reason.
"""
from __future__ import annotations

import csv
import io
import json
import re
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path

try:  # untrusted uploads on the web version: refuse entity tricks
    from defusedxml.ElementTree import fromstring as _defused_fromstring
except ImportError:  # pragma: no cover - plain-ElementTree fallback refuses DOCTYPEs instead
    _defused_fromstring = None

EMAIL_RE = re.compile(
    r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*"
    r"\.[A-Za-z]{2,63}$"
)
_EMAIL_SEARCH = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,63}")

SUPPORTED = {".csv", ".tsv", ".txt", ".xls", ".xlsx", ".xlsm", ".ods", ".xml", ".json", ".jsonl", ".ndjson", ".vcf"}


def _key(name: object) -> str:
    """'E-mail Address' -> 'emailaddress', 'Prénom' -> 'prenom'."""
    text = unicodedata.normalize("NFKD", str(name))
    text = "".join(c for c in text if not unicodedata.combining(c))
    return "".join(c for c in text.casefold() if c.isalnum())


_ALIASES: dict[str, list[str]] = {
    "email": ["email", "emailaddress", "mail", "emailid", "e-mail", "courriel", "adressecourriel",
              "adresseemail", "adressemail", "correo", "correoelectronico", "emailadresse",
              "epost", "contactemail", "workemail", "businessemail", "primaryemail", "emailaddr",
              "البريدالإلكتروني", "البريد", "邮箱", "电子邮件", "メールアドレス", "электроннаяпочта"],
    "language": ["language", "lang", "locale", "preferredlanguage", "languagepreference", "preferredlang",
                 "languagecode", "langcode", "communicationlanguage", "contactlanguage", "culture",
                 "langue", "languepreferee", "idioma", "idiomapreferido", "sprache", "bevorzugtesprache",
                 "lingua", "linguapreferita", "taal", "اللغة", "语言", "言語", "язык"],
    "first_name": ["firstname", "first", "givenname", "fname", "forename", "prenom", "nombre",
                   "vorname", "nome", "primeironome", "voornaam", "الاسمالأول", "名"],
    "last_name": ["lastname", "last", "surname", "familyname", "lname", "nomdefamille", "apellido",
                  "apellidos", "nachname", "sobrenome", "cognome", "achternaam", "اسمالعائلة", "姓"],
    "full_name": ["name", "fullname", "contactname", "displayname", "nomcomplet", "nombrecompleto",
                  "vollstandigername", "nomecompleto", "الاسم", "姓名"],
    "company": ["company", "companyname", "organization", "organisation", "org", "account",
                "accountname", "employer", "societe", "entreprise", "empresa", "firma",
                "unternehmen", "azienda", "bedrijf", "الشركة", "公司"],
    "country": ["country", "countrycode", "countryname", "nation", "pays", "pais", "land",
                "paese", "الدولة", "البلد", "国家"],
    "title": ["title", "jobtitle", "position", "role", "poste", "fonction", "cargo", "puesto",
              "berufsbezeichnung", "titolo", "المسمىالوظيفي", "职位"],
}
ALIASES: dict[str, str] = {_key(alias): canonical for canonical, aliases in _ALIASES.items() for alias in aliases}
# "nom" is a last name in French but a full name in Catalan/Occitan; French is far more common.
ALIASES.setdefault("nom", "last_name")


@dataclass
class Contact:
    email: str
    language: str = ""
    first_name: str = ""
    last_name: str = ""
    company: str = ""
    country: str = ""
    title: str = ""
    extra: dict[str, str] = field(default_factory=dict)
    source: str = ""

    @property
    def full_name(self) -> str:
        return " ".join(p for p in (self.first_name, self.last_name) if p)

    def template_vars(self) -> dict[str, str]:
        """Everything a template can use: standard fields plus every extra column."""
        return {
            **self.extra,
            "email": self.email,
            "language": self.language,
            "first_name": self.first_name,
            "last_name": self.last_name,
            "full_name": self.full_name,
            "company": self.company,
            "country": self.country,
            "title": self.title,
        }


@dataclass
class Rejected:
    source: str
    reason: str
    raw: dict[str, str]


@dataclass
class ImportResult:
    contacts: list[Contact] = field(default_factory=list)
    rejected: list[Rejected] = field(default_factory=list)
    columns: dict[str, dict[str, str]] = field(default_factory=dict)  # file -> {original column: field}
    merged_duplicates: int = 0


class ImportErrorWithHint(Exception):
    """An import problem the user can fix; the message says how."""


# --------------------------------------------------------------------------- readers
# Each reader returns a list of records: (row label, {column: value}).
Record = tuple[str, dict[str, str]]


def _clean(value: object) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if text.lower() in {"nan", "nat", "none"}:
        return ""
    # Excel turns 12345 into 12345.0 when the column also holds blanks.
    if re.fullmatch(r"-?\d+\.0", text):
        text = text[:-2]
    return text


def _decode(data: bytes, encoding: str | None) -> str:
    if encoding:
        return data.decode(encoding)
    for candidate in ("utf-8-sig", "utf-16") if data[:2] in (b"\xff\xfe", b"\xfe\xff") else ("utf-8-sig",):
        try:
            return data.decode(candidate)
        except UnicodeDecodeError:
            pass
    try:
        return data.decode("cp1252")  # Excel "CSV" on Windows
    except UnicodeDecodeError:
        return data.decode("latin-1")


def _rows_to_records(rows: list[list[object]], label: str) -> list[Record]:
    """Find the header row (skipping title rows) and turn rows into dicts."""
    rows = [[_clean(c) for c in row] for row in rows]
    rows = [row for row in rows if any(row)]
    if not rows:
        return []
    header_index = None
    for i, row in enumerate(rows[:25]):
        if any(ALIASES.get(_key(cell)) == "email" for cell in row):
            header_index = i
            break
    if header_index is None:
        # No recognisable header. If the first row holds an address, there is no header at all.
        if any(EMAIL_RE.match(c) for c in rows[0]):
            header = [f"column{i + 1}" for i in range(max(len(r) for r in rows))]
            body_start = 0
        else:
            header, body_start = rows[0], 1
    else:
        header, body_start = rows[header_index], header_index + 1
    header = [h or f"column{i + 1}" for i, h in enumerate(header)]
    records: list[Record] = []
    for offset, row in enumerate(rows[body_start:], start=body_start + 1):
        record = {header[i] if i < len(header) else f"column{i + 1}": v for i, v in enumerate(row)}
        records.append((f"{label} row {offset}", record))
    return records


def _read_delimited(name: str, data: bytes, encoding: str | None, delimiter: str | None) -> list[Record]:
    text = _decode(data, encoding)
    if delimiter is None:
        if name.lower().endswith(".tsv"):
            delimiter = "\t"
        else:
            sample = "\n".join(text.splitlines()[:50])
            try:
                delimiter = csv.Sniffer().sniff(sample, delimiters=",;\t|").delimiter
            except csv.Error:
                delimiter = ","  # one column: a plain list of addresses
    rows = list(csv.reader(io.StringIO(text), delimiter=delimiter))
    return _rows_to_records(rows, name)


# Spreadsheets are read without pandas so the web version stays small:
# openpyxl for .xlsx/.xlsm, xlrd for .xls, and the ODF XML itself for .ods.
_MAX_REPEAT = 1000  # ODS files mark trailing blank cells as "repeated 16384 times"


def _sheets_xlsx(data: bytes) -> dict[str, list[list[object]]]:
    try:
        import openpyxl
    except ImportError as exc:  # pragma: no cover
        raise ImportErrorWithHint("Reading .xlsx files needs openpyxl: pip install openpyxl") from exc
    book = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    try:
        return {ws.title: [list(row) for row in ws.iter_rows(values_only=True)] for ws in book.worksheets}
    finally:
        book.close()


def _sheets_xls(data: bytes) -> dict[str, list[list[object]]]:
    try:
        import xlrd
    except ImportError as exc:  # pragma: no cover
        raise ImportErrorWithHint("Reading .xls files needs xlrd: pip install xlrd") from exc
    book = xlrd.open_workbook(file_contents=data)
    return {sh.name: [sh.row_values(i) for i in range(sh.nrows)] for sh in book.sheets()}


def _sheets_ods(data: bytes) -> dict[str, list[list[object]]]:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            root = _parse_xml(archive.read("content.xml"), "content.xml")
    except (zipfile.BadZipFile, KeyError) as exc:
        raise ImportErrorWithHint(f"Not a valid OpenDocument spreadsheet: {exc}") from exc
    sheets: dict[str, list[list[object]]] = {}
    for table in (e for e in root.iter() if _local(e.tag) == "table"):
        name = next((v for k, v in table.attrib.items() if _local(k) == "name"), f"Sheet{len(sheets) + 1}")
        rows: list[list[object]] = []
        for row in (e for e in table.iter() if _local(e.tag) == "table-row"):
            values: list[object] = []
            for cell in row:
                if _local(cell.tag) not in {"table-cell", "covered-table-cell"}:
                    continue
                text = "\n".join("".join(p.itertext()) for p in cell if _local(p.tag) == "p")
                repeat = int(next((v for k, v in cell.attrib.items() if _local(k) == "number-columns-repeated"), 1))
                values.extend([text] * min(repeat, _MAX_REPEAT))
            while values and not values[-1]:
                values.pop()
            repeat = int(next((v for k, v in row.attrib.items() if _local(k) == "number-rows-repeated"), 1))
            rows.extend([values] * (min(repeat, _MAX_REPEAT) if values else 1))
        sheets[name] = rows
    return sheets


def _read_spreadsheet(name: str, data: bytes, sheet: str | None) -> list[Record]:
    suffix = Path(name).suffix.lower()
    reader = {".xls": _sheets_xls, ".ods": _sheets_ods}.get(suffix, _sheets_xlsx)
    try:
        book = reader(data)
    except ImportErrorWithHint:
        raise
    except Exception as exc:  # corrupt or mislabelled file
        raise ImportErrorWithHint(f"{name} could not be read as a {suffix} spreadsheet: {exc}") from exc
    if sheet and sheet.lower() != "all":
        matches = {n: rows for n, rows in book.items() if str(n).lower() == sheet.lower()}
        if not matches and sheet.isdigit() and int(sheet) < len(book):
            key = list(book)[int(sheet)]
            matches = {key: book[key]}
        if not matches:
            raise ImportErrorWithHint(f"{name} has no sheet {sheet!r}. Sheets: {', '.join(map(str, book))}")
        book = matches
    elif not sheet:
        # Default: every sheet that has an email column (most files have just one).
        def has_email(rows: list[list[object]]) -> bool:
            cells = (c for row in rows[:1000] for c in row if c is not None)
            return any(_EMAIL_SEARCH.search(str(c)) for c in cells)
        with_email = {n: rows for n, rows in book.items() if has_email(rows)}
        book = with_email or dict(list(book.items())[:1])
    records: list[Record] = []
    for sheet_name, rows in book.items():
        label = name if len(book) == 1 else f"{name} [{sheet_name}]"
        records.extend(_rows_to_records(rows, label))
    return records


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _parse_xml(data: bytes, name: str) -> ET.Element:
    """Parse untrusted XML: no entity expansion ("billion laughs"), no external entities."""
    try:
        if _defused_fromstring is not None:
            return _defused_fromstring(data)
        if re.search(rb"<!(DOCTYPE|ENTITY)", data[:4096], re.I):
            raise ImportErrorWithHint(f"{name}: XML with a DOCTYPE is not accepted.")
        return ET.fromstring(data)
    except ET.ParseError as exc:
        raise ImportErrorWithHint(f"{name} is not well-formed XML: {exc}") from exc
    except ValueError as exc:  # defusedxml's EntitiesForbidden, DTDForbidden...
        raise ImportErrorWithHint(f"{name}: XML entities and DTDs are not accepted ({type(exc).__name__}).") from exc


def _read_xml(name: str, data: bytes) -> list[Record]:
    """Any XML where each contact is one element, with fields as child elements or attributes.

    <contacts><contact lang="fr"><email>a@b.fr</email><firstName>Ana</firstName></contact></contacts>
    Excel's "XML Spreadsheet 2003" files are read as a sheet.
    """
    root = _parse_xml(data, name)
    if _local(root.tag) == "Workbook":
        return _read_xml_spreadsheet(root, name)
    def direct_fields(element: ET.Element) -> dict[str, str]:
        fields = {_local(k): v.strip() for k, v in element.attrib.items()}
        for child in element:
            if len(child) == 0:
                fields.setdefault(_local(child.tag), (child.text or "").strip())
                for k, v in child.attrib.items():
                    fields.setdefault(f"{_local(child.tag)}_{_local(k)}", v.strip())
        return fields

    def is_record(element: ET.Element) -> bool:
        return any(clean_email(v) for v in direct_fields(element).values())

    def collect(element: ET.Element, fields: dict[str, str]) -> None:
        # Nested groups such as <address><country>FR</country></address>, but not nested contacts.
        for child in element:
            if len(child) and not is_record(child):
                for k, v in direct_fields(child).items():
                    fields.setdefault(k, v)
                collect(child, fields)

    # Elements holding an address tell us the record tag (<contact>, <prospect>, <row>...).
    # Every element with that tag is then a record, so ones with a bad or missing address are reported.
    record_tags = {_local(e.tag) for e in root.iter() if is_record(e)}
    records: list[Record] = []
    for element in root.iter():
        if _local(element.tag) in record_tags:
            fields = direct_fields(element)
            collect(element, fields)
            records.append((f"{name} <{_local(element.tag)}> #{len(records) + 1}", fields))
    return records


def _read_xml_spreadsheet(root: ET.Element, label: str) -> list[Record]:
    rows: list[list[object]] = []
    for row in root.iter():
        if _local(row.tag) != "Row":
            continue
        values: list[object] = []
        for cell in row:
            if _local(cell.tag) != "Cell":
                continue
            index = next((v for k, v in cell.attrib.items() if _local(k) == "Index"), None)
            if index:
                values.extend([""] * (int(index) - 1 - len(values)))
            data = next((d for d in cell if _local(d.tag) == "Data"), None)
            values.append("".join(data.itertext()) if data is not None else "")
        rows.append(values)
    return _rows_to_records(rows, label)


def _find_record_list(data: object) -> list[dict]:
    if isinstance(data, list) and data and all(isinstance(x, dict) for x in data):
        return data
    if isinstance(data, dict):
        for value in data.values():
            found = _find_record_list(value)
            if found:
                return found
    return []


def _flatten(record: dict, prefix: str = "") -> dict[str, str]:
    flat: dict[str, str] = {}
    for key, value in record.items():
        name = f"{prefix}{key}"
        if isinstance(value, dict):
            flat.update(_flatten(value, f"{name}_"))
        elif isinstance(value, list):
            flat[name] = ", ".join(str(v) for v in value if not isinstance(v, (dict, list)))
        else:
            flat[name] = _clean(value)
    return flat


def _read_json(name: str, data: bytes, encoding: str | None) -> list[Record]:
    text = _decode(data, encoding)
    try:
        if Path(name).suffix.lower() in {".jsonl", ".ndjson"}:
            items = [json.loads(line) for line in text.splitlines() if line.strip()]
            items = [item for item in items if isinstance(item, dict)]
        else:
            items = _find_record_list(json.loads(text))
    except json.JSONDecodeError as exc:
        raise ImportErrorWithHint(f"{name} is not valid JSON: {exc}") from exc
    return [(f"{name} item {i}", _flatten(item)) for i, item in enumerate(items, start=1)]


def _read_vcf(name: str, data: bytes, encoding: str | None) -> list[Record]:
    text = _decode(data, encoding)
    text = re.sub(r"\r?\n[ \t]", "", text)  # unfold continuation lines
    records: list[Record] = []
    card: dict[str, str] | None = None
    for line in text.splitlines():
        upper = line.upper()
        if upper.startswith("BEGIN:VCARD"):
            card = {}
        elif upper.startswith("END:VCARD") and card is not None:
            records.append((f"{name} card {len(records) + 1}", card))
            card = None
        elif card is not None and ":" in line:
            name, value = line.split(":", 1)
            prop = name.split(";")[0].split(".")[-1].upper()
            if prop == "EMAIL":
                card.setdefault("email", value.strip())
            elif prop == "LANG":
                card.setdefault("language", value.strip())
            elif prop == "N":
                parts = (value.split(";") + [""] * 2)[:2]
                card.setdefault("last_name", parts[0].strip())
                card.setdefault("first_name", parts[1].strip())
            elif prop == "FN":
                card.setdefault("full_name", value.strip())
            elif prop == "ORG":
                card.setdefault("company", value.split(";")[0].strip())
            elif prop == "TITLE":
                card.setdefault("title", value.strip())
            elif prop == "ADR":
                parts = value.split(";")
                if len(parts) >= 7 and parts[6].strip():
                    card.setdefault("country", parts[6].strip())
    return records


def read_bytes(name: str, data: bytes, *, sheet: str | None = None, encoding: str | None = None,
               delimiter: str | None = None) -> list[Record]:
    """Read one file's content; ``name`` is only used for its extension and in messages."""
    suffix = Path(name).suffix.lower()
    if suffix in {".csv", ".tsv", ".txt"}:
        return _read_delimited(name, data, encoding, delimiter)
    if suffix in {".xls", ".xlsx", ".xlsm", ".ods"}:
        head = data[:512].lstrip(b"\xef\xbb\xbf \t\r\n")
        if suffix == ".xls" and head.startswith(b"<"):
            # Many tools export HTML or XML with an .xls name.
            return _read_xml(name, data) if head.startswith(b"<?xml") else _read_html_table(name, data, encoding)
        return _read_spreadsheet(name, data, sheet)
    if suffix == ".xml":
        return _read_xml(name, data)
    if suffix in {".json", ".jsonl", ".ndjson"}:
        return _read_json(name, data, encoding)
    if suffix == ".vcf":
        return _read_vcf(name, data, encoding)
    raise ImportErrorWithHint(f"Unsupported file type {suffix or '(none)'!r} ({name}). "
                              f"Supported: {', '.join(sorted(SUPPORTED))}")


def read_records(path: str | Path, *, sheet: str | None = None, encoding: str | None = None,
                 delimiter: str | None = None) -> list[Record]:
    path = Path(path)
    if not path.is_file():
        raise ImportErrorWithHint(f"File not found: {path}")
    return read_bytes(path.name, path.read_bytes(), sheet=sheet, encoding=encoding, delimiter=delimiter)


class _TableParser(HTMLParser):
    """Rows of every <table> in an HTML page (what "Export to Excel" often produces)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[list[str]] = []
        self._row: list[str] | None = None
        self._cell: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag == "tr":
            self._row = []
        elif tag in {"td", "th"} and self._row is not None:
            self._cell = []
        elif tag == "br" and self._cell is not None:
            self._cell.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"td", "th"} and self._row is not None and self._cell is not None:
            self._row.append(" ".join("".join(self._cell).split()))
            self._cell = None
        elif tag == "tr" and self._row is not None:
            self.rows.append(self._row)
            self._row = None

    def handle_data(self, data: str) -> None:
        if self._cell is not None:
            self._cell.append(data)


def _read_html_table(name: str, data: bytes, encoding: str | None) -> list[Record]:
    parser = _TableParser()
    parser.feed(_decode(data, encoding))
    parser.close()
    return _rows_to_records(parser.rows, name)


# --------------------------------------------------------------------------- contacts
def clean_email(value: str) -> str | None:
    """Return a normalised address, or None if there is no valid one."""
    text = _clean(value)
    if not text:
        return None
    match = re.search(r"<([^<>]+)>", text)  # "Ana Silva <ana@x.com>"
    if match:
        text = match.group(1)
    text = text.strip().strip("'\"").removeprefix("mailto:").removeprefix("MAILTO:")
    text = re.split(r"[;,\s]+", text.strip())[0] if text else ""
    if not EMAIL_RE.match(text):
        return None
    local, domain = text.rsplit("@", 1)
    if ".." in local or local.startswith(".") or local.endswith("."):
        return None
    return f"{local}@{domain.lower()}"


def _map_columns(columns: list[str], records: list[dict[str, str]]) -> dict[str, str]:
    mapping: dict[str, str] = {}
    used: set[str] = set()
    for column in columns:
        canonical = ALIASES.get(_key(column))
        if canonical is None and re.search(r"[_.]", column):
            # Flattened nested keys: "address_country" -> country, "company_name" already matches.
            canonical = ALIASES.get(_key(re.split(r"[_.]", column)[-1]))
        if canonical and canonical not in used:
            mapping[column] = canonical
            used.add(canonical)
    if "email" not in used:
        # Pick the column that holds the most addresses.
        best, best_hits = None, 0
        for column in columns:
            hits = sum(1 for r in records[:500] if clean_email(r.get(column, "")))
            if hits > best_hits:
                best, best_hits = column, hits
        if best is not None:
            mapping[best] = "email"
    return mapping


def build_contacts(records: list[Record], result: ImportResult, seen: dict[str, Contact], file_label: str) -> None:
    if not records:
        return
    columns: list[str] = []
    for _, record in records:
        for column in record:
            if column not in columns:
                columns.append(column)
    mapping = _map_columns(columns, [r for _, r in records])
    result.columns[file_label] = {c: mapping.get(c, _key(c) or c) for c in columns}
    if "email" not in mapping.values():
        raise ImportErrorWithHint(
            f"{file_label}: no email column found. Columns are: {', '.join(columns)}. "
            "Name the column 'email' or make sure it holds addresses.")

    for label, record in records:
        values = {"email": "", "language": "", "first_name": "", "last_name": "", "company": "",
                  "country": "", "title": "", "full_name": ""}
        extra: dict[str, str] = {}
        for column, value in record.items():
            target = mapping.get(column)
            if target:
                values[target] = _clean(value)
            else:
                name = _key(column) or column
                if _clean(value):
                    extra[name] = _clean(value)
        email = clean_email(values["email"])
        if not email:
            reason = "no email address" if not values["email"] else f"invalid email {values['email']!r}"
            result.rejected.append(Rejected(label, reason, dict(record)))
            continue
        if values["full_name"] and not (values["first_name"] or values["last_name"]):
            first, _, last = values["full_name"].partition(" ")
            values["first_name"], values["last_name"] = first, last.strip()
        contact = Contact(email=email, language=values["language"], first_name=values["first_name"],
                          last_name=values["last_name"], company=values["company"], country=values["country"],
                          title=values["title"], extra=extra, source=label)
        existing = seen.get(email.lower())
        if existing:
            result.merged_duplicates += 1
            for name in ("language", "first_name", "last_name", "company", "country", "title"):
                if not getattr(existing, name) and getattr(contact, name):
                    setattr(existing, name, getattr(contact, name))
            for k, v in contact.extra.items():
                existing.extra.setdefault(k, v)
            continue
        seen[email.lower()] = contact
        result.contacts.append(contact)


def load_contacts(paths: list[str | Path] | str | Path, *, sheet: str | None = None,
                  encoding: str | None = None, delimiter: str | None = None) -> ImportResult:
    """Read one or more files into one de-duplicated contact list."""
    if isinstance(paths, (str, Path)):
        paths = [paths]
    result = ImportResult()
    seen: dict[str, Contact] = {}
    for path in paths:
        records = read_records(path, sheet=sheet, encoding=encoding, delimiter=delimiter)
        build_contacts(records, result, seen, Path(path).name)
    return result


def load_contacts_from_bytes(files: list[tuple[str, bytes]], *, sheet: str | None = None,
                             encoding: str | None = None, delimiter: str | None = None) -> ImportResult:
    """Same as :func:`load_contacts` for uploaded files: a list of (file name, content)."""
    result = ImportResult()
    seen: dict[str, Contact] = {}
    for name, data in files:
        records = read_bytes(name, data, sheet=sheet, encoding=encoding, delimiter=delimiter)
        build_contacts(records, result, seen, name)
    return result


def parse_email_list(text: str) -> set[str]:
    """Addresses in free text: one per line, or separated by commas, semicolons or spaces."""
    found = set()
    for token in re.split(r"[\s,;]+", text or ""):
        email = clean_email(token)
        if email:
            found.add(email.lower())
    return found


def load_email_set(path: str | Path | None) -> set[str]:
    """Read a suppression list (one address per line, or any supported contact file)."""
    if not path:
        return set()
    path = Path(path)
    if not path.exists():
        return set()
    if path.suffix.lower() in {".txt", ""}:
        return parse_email_list(_decode(path.read_bytes(), None))
    return {c.email.lower() for c in load_contacts(path).contacts}
