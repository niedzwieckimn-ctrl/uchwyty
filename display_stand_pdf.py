"""Frozen display-stand protocols rendered with the warehouse document typography."""
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import Image, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from remanent_pdf import _font

COPY = {
    "pl": (
        "Protokół przekazania ekspozytora do nieodpłatnego użytkowania", "Protokół zwrotu ekspozytora",
        "Protokół zmiany wyposażenia ekspozytora", "Przekazujący / właściciel", "Przyjmujący",
        "Data i miejsce", "Adres użytkowania", "Stan techniczny", "Uwagi", "Wartość konstrukcji",
        "Wartość wyposażenia", "Łączna wartość mienia", "LP|SKU|Nazwa|Wykończenie|Rozstaw|Ilość|Jedn. PLN|Razem PLN",
        "Podpis właściciela", "Podpis dystrybutora", "Przed operacją", "Po operacji",
        "Dodano|Zwrócono pełnowartościowe|Uszkodzone|Brak",
    ),
    "en": (
        "Display stand handover protocol for free use", "Display stand return protocol",
        "Display stand equipment change protocol", "Owner / issuer", "Recipient", "Date and place",
        "Display location", "Condition", "Notes", "Structure value", "Equipment value", "Total entrusted value",
        "No.|SKU|Name|Finish|Spacing|Qty|Unit PLN|Total PLN", "Owner signature", "Distributor signature",
        "Before", "After", "Added|Returned in good condition|Damaged|Missing",
    ),
    "de": (
        "Übergabeprotokoll für einen Aufsteller zur unentgeltlichen Nutzung", "Rückgabeprotokoll für einen Aufsteller",
        "Protokoll zur Änderung der Ausstattung", "Eigentümer / Übergeber", "Empfänger",
        "Datum und Ort", "Standort", "Technischer Zustand", "Bemerkungen", "Wert des Aufstellers",
        "Wert der Ausstattung", "Gesamtwert", "Nr.|SKU|Name|Oberfläche|Abstand|Anzahl|Einz. PLN|Summe PLN",
        "Unterschrift Eigentümer", "Unterschrift Händler", "Vorher", "Nachher",
        "Hinzugefügt|Einwandfrei zurückgegeben|Beschädigt|Fehlend",
    ),
    "es": (
        "Acta de entrega de un expositor para uso gratuito", "Acta de devolución del expositor",
        "Acta de cambio del equipamiento", "Propietario / entregante", "Receptor", "Fecha y lugar",
        "Ubicación", "Estado técnico", "Observaciones", "Valor de la estructura", "Valor del equipamiento",
        "Valor total", "N.º|SKU|Nombre|Acabado|Distancia|Cant.|Unidad PLN|Total PLN",
        "Firma del propietario", "Firma del distribuidor", "Antes", "Después",
        "Añadido|Devuelto en buen estado|Dañado|Faltante",
    ),
    "it": (
        "Verbale di consegna di un espositore in uso gratuito", "Verbale di restituzione dell’espositore",
        "Verbale di modifica della dotazione", "Proprietario / consegnante", "Ricevente", "Data e luogo",
        "Luogo di utilizzo", "Condizioni tecniche", "Note", "Valore della struttura", "Valore della dotazione",
        "Valore totale", "N.|SKU|Nome|Finitura|Interasse|Qtà|Unità PLN|Totale PLN",
        "Firma del proprietario", "Firma del distributore", "Prima", "Dopo",
        "Aggiunto|Restituito integro|Danneggiato|Mancante",
    ),
}

TERMS = {
    "pl": """Ekspozytor wraz z wyposażeniem pozostaje własnością firmy Niedźwieccy.
Przekazanie następuje nieodpłatnie w celu prezentacji i promocji produktów, bez przeniesienia prawa własności.
Przyjmujący zobowiązuje się do należytej dbałości o powierzone mienie.
Sprzedaż, demontaż, modyfikacja, przekazanie osobom trzecim lub zmiana miejsca użytkowania wymagają zgody właściciela.
Przyjmujący informuje właściciela o uszkodzeniach, brakach i utracie wyposażenia.
Właściciel może zażądać zwrotu. Przyjmujący udostępni ekspozytor do odbioru.""",
    "en": """The display stand and its equipment remain the property of Niedźwieccy.
The stand is provided free of charge to present and promote products, without transfer of ownership.
The recipient shall take proper care of the entrusted property.
Sale, disassembly, modification, transfer to third parties or relocation requires the owner's consent.
The recipient shall notify the owner of damage, shortages or loss.
The owner may request return. The recipient shall make the stand available for collection.""",
    "de": """Der Aufsteller einschließlich Ausstattung bleibt Eigentum von Niedźwieccy.
Die Überlassung zur Präsentation und Werbung ist unentgeltlich und überträgt kein Eigentum.
Der Empfänger behandelt das anvertraute Eigentum sorgfältig.
Verkauf, Demontage, Umbau, Weitergabe oder Standortwechsel bedürfen der Zustimmung des Eigentümers.
Der Empfänger meldet Schäden, Fehlbestände und Verlust.
Der Eigentümer kann die Rückgabe verlangen. Der Empfänger stellt den Aufsteller zur Abholung bereit.""",
    "es": """El expositor y sus accesorios siguen siendo propiedad de Niedźwieccy.
La entrega es gratuita para mostrar y promocionar productos y no transfiere la propiedad.
El receptor cuidará debidamente los bienes confiados.
La venta, el desmontaje, la modificación, la cesión a terceros o el traslado requieren consentimiento del propietario.
El receptor comunicará daños, faltas y pérdidas.
El propietario puede solicitar la devolución. El receptor pondrá el expositor a disposición para su recogida.""",
    "it": """L’espositore e la dotazione restano di proprietà di Niedźwieccy.
La consegna è gratuita per presentare e promuovere i prodotti e non trasferisce la proprietà.
Il ricevente custodisce con cura i beni affidati.
Vendita, smontaggio, modifica, cessione a terzi o trasferimento richiedono il consenso del proprietario.
Il ricevente comunica danni, mancanze e smarrimenti.
Il proprietario può chiedere la restituzione. Il ricevente rende disponibile l’espositore per il ritiro.""",
}


def number(prefix, identity):
    return f"{prefix}-{identity:04d}"


def money(value):
    return Decimal(str(value or 0)).quantize(Decimal("0.01"))


def holdings(items):
    return sum((money(i["custody_unit_value"]) * sum(i[k] for k in ("mounted", "damaged", "missing"))
                for i in items), Decimal("0.00"))


def protocol_pdf(document_type, event_id, snapshot, language, logo_path=None):
    labels = COPY.get(language, COPY["pl"])
    title = labels[("handover", "return", "change").index(document_type)]
    stand, details = snapshot["stand"], snapshot["details"]
    previous, current = snapshot["previous_items"], snapshot["items"]
    items = previous if document_type == "return" else current
    buffer = BytesIO()
    font = _font()
    body = ParagraphStyle("DisplayText", fontName=font, fontSize=9, leading=13, spaceAfter=5)
    heading = ParagraphStyle("DisplayHeading", parent=body, fontSize=16, leading=21,
                             textColor=colors.HexColor("#12213c"), spaceAfter=11)
    small = ParagraphStyle("DisplayCell", parent=body, fontSize=7.5, leading=10, spaceAfter=0)

    def paragraph(value, style=body):
        return Paragraph(escape(str(value or "")).replace("\n", "<br/>"), style)

    def field(name, value):
        return paragraph(f"{name}: {value or '—'}")

    def table(rows, widths):
        t = Table([[paragraph(x, small) for x in row] for row in rows], colWidths=widths, repeatRows=1)
        t.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eaf0fb")),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LINEBELOW", (0, 0), (-1, -1), .35, colors.HexColor("#dce4ef")),
        ]))
        return t

    story = []
    if logo_path and Path(logo_path).is_file():
        logo = Image(logo_path)
        logo._restrictSize(30 * mm, 18 * mm)
        logo.hAlign = "LEFT"
        story.extend((logo, Spacer(1, 4 * mm)))
    story.extend((paragraph(title, heading), paragraph(
        f"{number('PEXP', event_id)}  /  {number('EXP', stand['id'])}  /  {stand['name']}")))
    for label, obj in ((labels[3], snapshot["company"]), (labels[4], snapshot["customer"])):
        story.append(field(label, " · ".join(str(obj[k]) for k in ("name", "address", "nip") if obj.get(k))))
    location = stand["location"] or snapshot.get("previous_location")
    for label, value in ((labels[5], f"{details['date']} · {details['place']}"), (labels[6], location),
                         (labels[7], details["condition"]), (labels[8], details.get("note"))):
        story.append(field(label, value))

    def item_table(lines):
        rows = [labels[12].split("|")]
        for n, line in enumerate(lines, 1):
            qty = line["mounted"] + line["damaged"] + line["missing"]
            unit = money(line["custody_unit_value"])
            rows.append([n, line["sku"], line["model"] or line["name"], line["finish"], line["spacing"],
                         qty, f"{unit:.2f}", f"{unit * qty:.2f}"])
        return table(rows, [10*mm, 31*mm, 31*mm, 26*mm, 20*mm, 13*mm, 20*mm, 21*mm])

    if document_type != "handover":
        story.extend((paragraph(labels[15]), item_table(previous), Spacer(1, 3 * mm), paragraph(labels[16])))
    story.append(item_table(current))
    if snapshot["changes"]:
        lookup = {i["product_id"]: i["sku"] for i in previous + current}
        movement = [["SKU", *labels[17].split("|")]]
        for m in snapshot["changes"]:
            movement.append([lookup.get(m["product_id"], m["product_id"]), *(str(m.get(k, 0)) for k in
                             ("add", "good", "damaged", "missing"))])
        story.extend((Spacer(1, 3 * mm), table(movement, [32*mm, 32*mm, 44*mm, 32*mm, 32*mm])))
    structure = money(stand["construction_value"])
    equipment = holdings(items)
    for label, value in zip(labels[9:12], (structure, equipment, structure + equipment)):
        story.append(field(label, f"{value:.2f} PLN"))
    if document_type == "handover":
        story.append(paragraph(details["terms"]))
    signatures = [[paragraph("________________________"), paragraph("________________________")],
                  [paragraph(labels[13]), paragraph(labels[14])]]
    story.extend((Spacer(1, 8 * mm), Table(signatures, colWidths=[86*mm, 86*mm])))
    SimpleDocTemplate(buffer, pagesize=A4, leftMargin=19*mm, rightMargin=19*mm,
                      topMargin=16*mm, bottomMargin=16*mm, title=title).build(story)
    return buffer.getvalue()
