import json
from pathlib import Path

import pandas as pd
import pytest

from polymail.importers import ImportErrorWithHint, clean_email, load_contacts

SAMPLES = Path(__file__).resolve().parent.parent / "samples"


@pytest.mark.parametrize("value, expected", [
    ("ana@Example.COM", "ana@example.com"),
    ("  ana@example.com ", "ana@example.com"),
    ("Ana García <ana@example.com>", "ana@example.com"),
    ("mailto:ana@example.com", "ana@example.com"),
    ("ana@example.com; ana2@example.com", "ana@example.com"),
    ("first.last+tag@sub.example.co.uk", "first.last+tag@sub.example.co.uk"),
    ("not-an-email", None), ("ana@", None), ("@example.com", None), ("a..b@example.com", None),
    ("ana@example", None), ("", None),
])
def test_clean_email(value, expected):
    assert clean_email(value) == expected


@pytest.mark.parametrize("suffix", ["csv", "xlsx", "ods", "json", "xml"])
def test_every_sample_format_gives_the_same_contacts(suffix):
    path = SAMPLES / f"contacts.{suffix}"
    if not path.exists():
        pytest.skip("run samples/make_samples.py first")
    result = load_contacts(path)
    assert len(result.contacts) == 12
    assert len(result.rejected) == 2
    assert result.merged_duplicates == 1
    by_email = {c.email: c for c in result.contacts}
    jean = by_email["jean.dupont@lumiere.example"]
    assert jean.language in {"Français", "fr"}  # first row wins...
    assert jean.extra.get("industry") == "Lighting"  # ...and the duplicate fills its blank field
    assert by_email["pierre.leroy@atelier.example"].country == "France"
    assert "carlos.ruiz@andes.example" in by_email


def test_csv_semicolon_windows_encoding_and_title_row(tmp_path):
    path = tmp_path / "export.csv"
    path.write_bytes("Export du CRM;;;\n\nCourriel;Prénom;Langue;Société\neli@example.fr;Élise;Français;Café Crème\n"
                     .encode("cp1252"))
    [contact] = load_contacts(path).contacts
    assert contact.email == "eli@example.fr"
    assert contact.first_name == "Élise"
    assert contact.language == "Français"
    assert contact.company == "Café Crème"


def test_headerless_list_of_addresses(tmp_path):
    path = tmp_path / "list.txt"
    path.write_text("a@example.com\nb@example.com\nbroken\n", encoding="utf-8")
    result = load_contacts(path)
    assert [c.email for c in result.contacts] == ["a@example.com", "b@example.com"]
    assert len(result.rejected) == 1


def test_xlsx_with_foreign_headers_and_extra_columns(tmp_path):
    path = tmp_path / "liste.xlsx"
    pd.DataFrame({"E-Mail-Adresse": ["k@example.de"], "Vorname": ["Klaus"], "Nachname": ["Weber"],
                  "Sprache": ["Deutsch"], "Branche": ["Chemie"], "PLZ": [10115]}).to_excel(path, index=False)
    [contact] = load_contacts(path).contacts
    assert (contact.email, contact.first_name, contact.last_name, contact.language) == \
        ("k@example.de", "Klaus", "Weber", "Deutsch")
    assert contact.extra == {"branche": "Chemie", "plz": "10115"}


def test_xlsx_sheet_selection(tmp_path):
    path = tmp_path / "book.xlsx"
    with pd.ExcelWriter(path) as xl:
        pd.DataFrame({"email": ["a@example.com"]}).to_excel(xl, sheet_name="EU", index=False)
        pd.DataFrame({"email": ["b@example.com"]}).to_excel(xl, sheet_name="US", index=False)
    assert {c.email for c in load_contacts(path).contacts} == {"a@example.com", "b@example.com"}
    assert [c.email for c in load_contacts(path, sheet="US").contacts] == ["b@example.com"]
    with pytest.raises(ImportErrorWithHint, match="no sheet"):
        load_contacts(path, sheet="APAC")


def test_xml_with_namespace_attributes_and_nesting(tmp_path):
    path = tmp_path / "crm.xml"
    path.write_text("""<?xml version="1.0"?>
<crm:export xmlns:crm="urn:crm">
  <crm:person email="ana@example.es" preferredLanguage="es">
    <crm:name><crm:first>Ana</crm:first></crm:name>
    <crm:org country="ES">Ventas</crm:org>
  </crm:person>
  <crm:person><crm:mail>bad</crm:mail></crm:person>
</crm:export>""", encoding="utf-8")
    result = load_contacts(path)
    [contact] = result.contacts
    assert (contact.email, contact.language, contact.first_name) == ("ana@example.es", "es", "Ana")
    assert len(result.rejected) == 1


def test_json_and_jsonl(tmp_path):
    (tmp_path / "a.json").write_text(json.dumps({"data": {"rows": [
        {"contact": {"email": "x@example.com", "lang": "fr"}}]}}), encoding="utf-8")
    (tmp_path / "b.jsonl").write_text('{"Email": "y@example.com", "Locale": "de_DE"}\n', encoding="utf-8")
    result = load_contacts([tmp_path / "a.json", tmp_path / "b.jsonl"])
    assert [(c.email, c.language) for c in result.contacts] == [("x@example.com", "fr"), ("y@example.com", "de_DE")]


def test_vcf(tmp_path):
    path = tmp_path / "cards.vcf"
    path.write_text("BEGIN:VCARD\r\nVERSION:4.0\r\nN:Rossi;Marco;;;\r\nEMAIL:marco@example.it\r\n"
                    "LANG:it\r\nORG:Aurora\r\nEND:VCARD\r\n", encoding="utf-8")
    [contact] = load_contacts(path).contacts
    assert (contact.email, contact.first_name, contact.last_name, contact.language, contact.company) == \
        ("marco@example.it", "Marco", "Rossi", "it", "Aurora")


def test_full_name_is_split_when_no_first_name(tmp_path):
    path = tmp_path / "n.csv"
    path.write_text("Name,Email\nMaria Lopez Diaz,m@example.com\n", encoding="utf-8")
    [contact] = load_contacts(path).contacts
    assert (contact.first_name, contact.last_name) == ("Maria", "Lopez Diaz")


def test_errors_explain_the_fix(tmp_path):
    (tmp_path / "x.pdf").write_bytes(b"%PDF")
    with pytest.raises(ImportErrorWithHint, match="Unsupported"):
        load_contacts(tmp_path / "x.pdf")
    (tmp_path / "nomail.csv").write_text("name,phone\nAna,123\n", encoding="utf-8")
    with pytest.raises(ImportErrorWithHint, match="no email column"):
        load_contacts(tmp_path / "nomail.csv")
    with pytest.raises(ImportErrorWithHint, match="not found"):
        load_contacts(tmp_path / "missing.csv")
