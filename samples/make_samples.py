"""Write the same synthetic prospect list in every supported format.

    python samples/make_samples.py

The list deliberately includes messy data: language written as codes, names and
weighted lists; a missing language; an untranslated language; a "Name <address>"
cell; an invalid address; a blank address; a duplicate in different case; and an
address that is on the suppression list.
"""
from __future__ import annotations

import csv
import json
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr

import pandas as pd

HERE = Path(__file__).parent
HEADER = ["Email Address", "First Name", "Last Name", "Company", "Country", "Preferred Language", "Industry"]
ROWS = [
    ["ana.garcia@ventas.example", "Ana", "García", "Ventas Globales", "Mexico", "es-MX", "Retail"],
    ["jean.dupont@lumiere.example", "Jean", "Dupont", "Lumière SA", "France", "Français", ""],
    ["lena.schmidt@nordwerk.example", "Lena", "Schmidt", "Nordwerk GmbH", "DE", "de", "Manufacturing"],
    ["joao.silva@horizonte.example", "João", "Silva", "Horizonte Ltda", "Brazil", "pt_BR", "Logistics"],
    ["omar.haddad@najm.example", "Omar", "Haddad", "Najm Trading", "Saudi Arabia", "Arabic", "Trading"],
    ["emily.chen@brightpath.example", "Emily", "Chen", "BrightPath Inc", "USA", "English", "Software"],
    ["sophie.martin@cobalt.example", "Sophie", "Martin", "Cobalt Conseil", "Canada", "fr-CA,fr;q=0.9,en;q=0.5", "Consulting"],
    ["marco.rossi@aurora.example", "Marco", "Rossi", "Aurora Srl", "Italy", "Italian", "Food"],
    ["yuki.tanaka@sakura.example", "Yuki", "Tanaka", "Sakura KK", "JP", "", "Electronics"],
    ["pierre.leroy@atelier.example", "Pierre", "Leroy", "Atelier Leroy", "France", "", "Design"],
    ["Carlos Ruiz <carlos.ruiz@andes.example>", "Carlos", "Ruiz", "Andes Corp", "Chile", "spa", "Mining"],
    ["not-an-email", "Bad", "Address", "Nowhere", "", "en", ""],
    ["", "No", "Address", "Nowhere", "", "fr", ""],
    ["JEAN.DUPONT@lumiere.example", "Jean", "Dupont", "Lumière SA", "France", "fr", "Lighting"],
    ["unsubscribed.person@old.example", "Former", "Contact", "Old Co", "UK", "en", ""],
]


def main() -> None:
    with open(HERE / "contacts.csv", "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(HEADER)
        writer.writerows(ROWS)

    frame = pd.DataFrame(ROWS, columns=HEADER)
    # A title row above the header, as many CRM exports have; the importer skips it.
    with pd.ExcelWriter(HERE / "contacts.xlsx", engine="openpyxl") as xl:
        pd.DataFrame([["Prospects - Q1 2027"]]).to_excel(xl, sheet_name="Prospects", header=False, index=False)
        frame.to_excel(xl, sheet_name="Prospects", index=False, startrow=2)
        pd.DataFrame([["Notes", "No addresses on this sheet"]]).to_excel(xl, sheet_name="Notes", header=False, index=False)
    frame.to_excel(HERE / "contacts.ods", index=False, engine="odf")

    # JSON with different key names and nesting: the importer flattens and matches them.
    items = [{"email": r[0], "firstName": r[1], "lastName": r[2], "company": {"name": r[3]},
              "address": {"country": r[4]}, "locale": r[5], "industry": r[6]} for r in ROWS]
    (HERE / "contacts.json").write_text(json.dumps({"prospects": items}, ensure_ascii=False, indent=2), encoding="utf-8")

    # XML: language as an attribute, country nested in <address>.
    lines = ['<?xml version="1.0" encoding="UTF-8"?>', "<prospects>"]
    for r in ROWS:
        lines.append(f"  <prospect lang={quoteattr(r[5])}>")
        lines.append(f"    <email>{escape(r[0])}</email>")
        lines.append(f"    <firstName>{escape(r[1])}</firstName><lastName>{escape(r[2])}</lastName>")
        lines.append(f"    <company>{escape(r[3])}</company>")
        lines.append(f"    <address><country>{escape(r[4])}</country></address>")
        lines.append(f"    <industry>{escape(r[6])}</industry>")
        lines.append("  </prospect>")
    lines.append("</prospects>")
    (HERE / "contacts.xml").write_text("\n".join(lines) + "\n", encoding="utf-8")

    cards = []
    for r in ROWS[:6]:
        cards.append("\r\n".join([
            "BEGIN:VCARD", "VERSION:4.0", f"N:{r[2]};{r[1]};;;", f"FN:{r[1]} {r[2]}",
            f"EMAIL;TYPE=work:{r[0]}", f"ORG:{r[3]}", f"LANG;PREF=1:{r[5]}", f"ADR;TYPE=work:;;;;;;{r[4]}",
            "END:VCARD"]))
    (HERE / "contacts.vcf").write_text("\r\n".join(cards) + "\r\n", encoding="utf-8")

    (HERE / "suppression.txt").write_text("# unsubscribed or bounced, one per line\nunsubscribed.person@old.example\n",
                                          encoding="utf-8")
    print("Wrote:", ", ".join(sorted(p.name for p in HERE.iterdir() if p.name.startswith(("contacts", "suppression")))))


if __name__ == "__main__":
    main()
