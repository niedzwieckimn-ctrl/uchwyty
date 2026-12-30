import io
import re
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from xml.sax.saxutils import escape

from reportlab.lib.colors import HexColor
from reportlab.lib.enums import TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.utils import ImageReader
from reportlab.lib.units import mm
from reportlab.platypus import (
    BaseDocTemplate, Frame, PageTemplate, Paragraph, Spacer, Table, TableStyle,
)
from foreign_shipping import shipping_amount


TEXTS = {
    "de": {"title":"Proformarechnung", "place":"Ort", "issue":"Ausstellungsdatum", "shipping":"Voraussichtlicher Versand", "shipping_value":"innerhalb von ca. 14 Tagen", "payment":"Zahlungsart", "payment_value":"Vorkasse / Überweisung", "due":"Zahlungsfrist", "seller":"Verkäufer", "buyer":"Käufer", "bank":"Bankverbindung (EUR / SEPA)", "pos":"Pos.", "article":"Artikel / SKU", "qty":"Menge", "unit":"Netto/Stk.", "value":"Nettowert", "vat":"USt.", "net":"Nettosumme", "shipping_cost":"Versandkosten", "total":"Gesamtbetrag", "note":"Hinweis: Dieses Dokument ist eine Proformarechnung und keine umsatzsteuerliche Rechnung. Die endgültige Rechnung wird im Zusammenhang mit der Ausführung der innergemeinschaftlichen Lieferung ausgestellt. Zahlung bitte in EUR per SEPA-Überweisung auf das oben angegebene Konto."},
    "en": {"title":"Proforma invoice", "place":"Place", "issue":"Issue date", "shipping":"Expected dispatch", "shipping_value":"within approximately 14 days", "payment":"Payment method", "payment_value":"Prepayment / bank transfer", "due":"Payment due", "seller":"Seller", "buyer":"Buyer", "bank":"Bank details (EUR / SEPA)", "pos":"No.", "article":"Item / SKU", "qty":"Qty", "unit":"Net/unit", "value":"Net value", "vat":"VAT", "net":"Net total", "shipping_cost":"Shipping", "total":"Total amount", "note":"Note: This document is a proforma invoice and is not a VAT invoice. The final invoice will be issued in connection with the intra-Community supply. Please pay in EUR by SEPA transfer to the account shown above."},
    "es": {"title":"Factura proforma", "place":"Lugar", "issue":"Fecha de emisión", "shipping":"Envío previsto", "shipping_value":"en aproximadamente 14 días", "payment":"Forma de pago", "payment_value":"Pago anticipado / transferencia", "due":"Fecha de pago", "seller":"Vendedor", "buyer":"Comprador", "bank":"Datos bancarios (EUR / SEPA)", "pos":"Pos.", "article":"Artículo / SKU", "qty":"Cant.", "unit":"Neto/ud.", "value":"Valor neto", "vat":"IVA", "net":"Total neto", "shipping_cost":"Transporte", "total":"Importe total", "note":"Nota: Este documento es una factura proforma y no una factura fiscal. La factura definitiva se emitirá en relación con la entrega intracomunitaria. El pago debe realizarse en EUR mediante transferencia SEPA a la cuenta indicada arriba."},
    "it": {"title":"Fattura proforma", "place":"Luogo", "issue":"Data emissione", "shipping":"Spedizione prevista", "shipping_value":"entro circa 14 giorni", "payment":"Metodo di pagamento", "payment_value":"Pagamento anticipato / bonifico", "due":"Scadenza pagamento", "seller":"Venditore", "buyer":"Acquirente", "bank":"Coordinate bancarie (EUR / SEPA)", "pos":"Pos.", "article":"Articolo / SKU", "qty":"Q.tà", "unit":"Netto/pz.", "value":"Valore netto", "vat":"IVA", "net":"Totale netto", "shipping_cost":"Spedizione", "total":"Importo totale", "note":"Nota: Il presente documento è una fattura proforma e non una fattura fiscale. La fattura definitiva sarà emessa in relazione alla cessione intracomunitaria. Pagamento in EUR tramite bonifico SEPA sul conto sopra indicato."},
}


def _money(value):
    amount = Decimal(str(value or 0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return f"{amount:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".") + " EUR"


def generate_proforma_pdf(order, items, company, language="de", logo_path="", iban="", bic="", bank_name="", place="Kotuszów"):
    language = language if language in TEXTS else "en"
    t = TEXTS[language]
    issue = date.today()
    created = str(order.get("created_at") or "")[:10]
    try:
        issue = datetime.strptime(created, "%Y-%m-%d").date()
    except Exception:
        pass
    order_id = int(order.get("id") or 0)
    proforma_no = f"PRO-{language.upper()}/{order_id}/{issue:%m/%Y}"
    regular, bold = company.get("pdf_font", "Helvetica"), company.get("pdf_font_bold", "Helvetica-Bold")
    buffer = io.BytesIO()
    page_width, page_height = A4
    margin = 16 * mm
    width = page_width - 2 * margin
    ink = HexColor("#142940")
    secondary = HexColor("#485C6D")
    bronze = HexColor("#87643B")
    rule = HexColor("#D7E0E5")
    tint = HexColor("#EDF2F5")
    white = HexColor("#FFFFFF")

    # Treat addresses and catalogue strings as plain text, including real line breaks.
    def paragraph(value, size=9, *, strong=False, color=ink, right=False, gap=0):
        lines = (" ".join(line.split()) for line in str(value).replace("\x00", "\n").splitlines())
        text = "<br/>".join(escape(line) for line in lines if line)
        return Paragraph(text, ParagraphStyle(
            "proforma", fontName=bold if strong else regular, fontSize=size,
            leading=size * 1.36, textColor=color, alignment=TA_RIGHT if right else TA_LEFT,
            spaceAfter=gap, splitLongWords=True, embeddedHyphenation=0,
        ))

    def label(value):
        return paragraph(value, 8.5, strong=True, color=bronze, gap=3)

    def table(rows, widths, style=(), repeat=0):
        base = [
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 0),
            ("RIGHTPADDING", (0, 0), (-1, -1), 0),
            ("TOPPADDING", (0, 0), (-1, -1), 0),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
        ]
        return Table(rows, colWidths=widths, style=TableStyle(base + list(style)),
                     repeatRows=repeat, hAlign="LEFT")

    def page_header(pdf, doc):
        pdf.saveState()
        # The company logo has generous white space above and below the artwork.
        if logo_path:
            try:
                pdf.drawImage(ImageReader(logo_path), margin - 10, page_height - 115,
                              width=123, height=119, preserveAspectRatio=True,
                              anchor="c", mask="auto")
            except (OSError, ValueError, TypeError):
                pass
        pdf.setFillColor(ink)
        pdf.setFont(bold, 22)
        pdf.drawRightString(page_width - margin, page_height - 51, t["title"])
        pdf.setFont(regular, 11)
        pdf.setFillColor(secondary)
        pdf.drawRightString(page_width - margin, page_height - 72, proforma_no)
        pdf.setStrokeColor(rule)
        pdf.setLineWidth(0.7)
        pdf.line(margin, page_height - 103, page_width - margin, page_height - 103)
        pdf.line(margin, 48, page_width - margin, 48)
        pdf.setStrokeColor(bronze)
        pdf.setLineWidth(1.7)
        pdf.line(margin, page_height - 103, margin + 44, page_height - 103)
        pdf.setFont(regular, 8)
        pdf.drawString(margin, 32, proforma_no)
        pdf.drawRightString(page_width - margin, 32, f"{t['title']}   /   {doc.page}")
        pdf.restoreState()

    doc = BaseDocTemplate(buffer, pagesize=A4, title=f"{t['title']} {proforma_no}",
                          author=company.get("company_name") or "Niedźwieccy")
    frame = Frame(margin, 62, width, page_height - 62 - 121,
                  leftPadding=0, rightPadding=0, topPadding=0, bottomPadding=0)
    doc.addPageTemplates(PageTemplate(id="proforma", frames=[frame], onPage=page_header))

    def detail(key, value):
        return [label(t[key]), paragraph(value, 9.5)]

    metadata = table([[detail("place", place), detail("issue", f"{issue:%d.%m.%Y}"),
                       detail("shipping", t["shipping_value"])]],
                     [width * .26, width * .33, width * .41],
                     [("RIGHTPADDING", (0, 0), (1, 0), 10)])

    def party(key, name, tax_no, address, phone, email):
        fields = [label(t[key]), paragraph(name or "", 10.1, strong=True, gap=3)]
        if address:
            address = re.sub(r",[ \t]+(?=\d{2}-\d{3}\s)", "\n", str(address))
            fields.append(paragraph(address, 9.2, gap=3))
        if tax_no:
            tax_label = "NIP" if key == "seller" else {
                "de": "USt-IdNr.", "en": "VAT ID", "es": "NIF", "it": "P. IVA",
            }[language]
            fields.append(paragraph(f"{tax_label}: {tax_no}"))
        fields.extend(paragraph(s, color=secondary) for s in (phone, email) if s)
        return fields

    seller = party("seller", company.get("company_name") or "Niedźwieccy",
                   company.get("nip"), company.get("address"), company.get("phone"), company.get("email"))
    buyer = party("buyer", order.get("customer_name"), order.get("customer_tax_no"),
                  order.get("customer_address"), order.get("customer_phone"), order.get("customer_email"))
    parties = table([[seller, buyer]], [width * .54, width * .46],
                    [("RIGHTPADDING", (0, 0), (0, 0), 14)])
    story = [metadata, Spacer(1, 24), parties, Spacer(1, 25)]

    rows = [[paragraph(t[key], 8.2, strong=True, color=white, right=i >= 2)
             for i, key in enumerate(("pos", "article", "qty", "unit", "value", "vat"))]]
    total = Decimal("0")
    for pos, item in enumerate(items, 1):
        qty = int(item.get("qty") or 0)
        unit = Decimal(str(item.get("unit_net_price") or item.get("net_price") or 0))
        value = unit * qty
        total += value
        name = item.get("model") or item.get("name")
        article = [paragraph(name, 9.4, strong=True, gap=1)] if name else []
        article.append(paragraph(item.get("sku") or "-", 8.6, color=secondary))
        rows.append([paragraph(pos, color=secondary), article, paragraph(qty, right=True),
                     paragraph(_money(unit), right=True), paragraph(_money(value), strong=True, right=True),
                     paragraph("0%", right=True)])
    columns = [39, width - 337, 51, 97, 104, 46]

    shipping = shipping_amount(order.get("shipping_cost_eur"))
    bank = [label(t["bank"])]
    if bank_name:
        bank.append(paragraph(bank_name, 9.4, strong=True, gap=2))
    bank.extend([paragraph(f"IBAN: {iban or '-'}", 9.2), paragraph(f"BIC: {bic or '-'}", 9.2),
                 Spacer(1, 11), label(t["payment"]), paragraph(t["payment_value"], 9.2)])
    amount_width = width * .46
    totals = [
        [paragraph(key, 9, color=secondary), paragraph(_money(val), right=True)]
        for key, val in ((t["net"], total), (t["vat"] + " 0%", 0), (t["shipping_cost"], shipping))
    ]
    totals.extend([
        [paragraph(t["total"], 10, strong=True), paragraph(_money(total + shipping), 12, strong=True, right=True)],
        [paragraph(t["due"], 8.7, color=secondary), paragraph(f"{issue + timedelta(days=7):%d.%m.%Y}", 9, right=True)],
    ])
    summary = table(totals, [amount_width * .53, amount_width * .47], [
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (0, -1), 9),
        ("RIGHTPADDING", (1, 0), (1, -1), 9),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ("BACKGROUND", (0, 3), (-1, 4), tint),
        ("TOPPADDING", (0, 3), (-1, 3), 9),
        ("TOPPADDING", (0, 4), (-1, 4), 0),
        ("BOTTOMPADDING", (0, 4), (-1, 4), 9),
    ])
    settlement = table([[bank, summary]], [width - amount_width, amount_width],
                       [("RIGHTPADDING", (0, 0), (0, 0), 14)])
    note = table([[paragraph(t["note"], 8.3, color=secondary)]], [width], [
        ("LINEABOVE", (0, 0), (-1, 0), .55, rule),
        ("TOPPADDING", (0, 0), (-1, 0), 11),
    ])
    # Keep payment details and the last items together on the final page.
    rows.append([[Spacer(1, 24), settlement, Spacer(1, 22), note], "", "", "", "", ""])
    story.append(table(rows, columns, [
        ("BACKGROUND", (0, 0), (-1, 0), ink),
        ("VALIGN", (0, 0), (-1, -2), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -2), 7),
        ("RIGHTPADDING", (0, 0), (-1, -2), 7),
        ("TOPPADDING", (0, 0), (-1, -2), 8),
        ("BOTTOMPADDING", (0, 0), (-1, -2), 8),
        ("LINEBELOW", (0, 0), (-1, -2), .55, rule),
        ("SPAN", (0, -1), (-1, -1)),
        ("NOSPLIT", (0, max(0, len(rows) - 3)), (-1, -1)),
    ], repeat=1))
    doc.build(story)
    buffer.seek(0)
    return buffer, f"{t['title'].replace(' ','_')}_{proforma_no.replace('/','_')}.pdf"
