"""Printable Polish partner display agreement, based on the supplied template."""
from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (
    BaseDocTemplate, Frame, KeepTogether, LongTable, NextPageTemplate, PageBreak,
    PageTemplate, Paragraph, Spacer, Table, TableStyle,
)

from display_stand_pdf import money


ASSETS = Path(__file__).with_name("static") / "display-agreement"
BRASS = colors.HexColor("#826634")
INK = colors.HexColor("#191919")
TINT = colors.HexColor("#EDE5D5")
RULE = colors.HexColor("#E5E3DE")
FONT = "CarlitoDisplay"
BOLD = "CarlitoDisplayBold"

TERMS = (
    ("§ 2. Przedmiot i cel", (
        "1. Udostępniający oddaje Dystrybutorowi nieodpłatnie do używania ekspozytor wraz z wyposażeniem określonym w protokole przekazania i załączniku nr 1, stanowiących integralną część umowy.",
        "2. Ekspozytor służy prezentacji i promocji produktów marki Niedźwieccy oraz wspieraniu ich sprzedaży. Umowa zostaje zawarta na czas nieokreślony.",
        "3. Do chwili przeniesienia własności ekspozytor i jego wyposażenie pozostają własnością Udostępniającego.",
    )),
    ("§ 3. Zasady użytkowania", (
        "1. Dystrybutor zobowiązuje się utrzymywać ekspozytor w należytym stanie, w miejscu dostępnym dla klientów, oraz używać go zgodnie z przeznaczeniem.",
        "2. Bez pisemnej zgody Udostępniającego Dystrybutor nie może zbywać, obciążać, przekazywać osobom trzecim ani demontować wyposażenia ekspozytora.",
        "3. Dystrybutor niezwłocznie informuje Udostępniającego o uszkodzeniu, utracie lub zmianie miejsca ekspozycji. Odpowiada za szkody wynikające z zawinionego naruszenia obowiązków, z wyłączeniem normalnego zużycia.",
    )),
    ("§ 4. Przeniesienie własności", (
        "1. Dystrybutor nabywa prawo do nieodpłatnego przejęcia ekspozytora wraz z wyposażeniem po osiągnięciu łącznej wartości 20 000,00 zł netto zrealizowanych i opłaconych zakupów produktów marki Niedźwieccy bezpośrednio od Udostępniającego, liczonych od dnia przekazania ekspozytora.",
        "2. Do progu nie zalicza się kosztów transportu, zamówień ekspozycyjnych, zamówień anulowanych ani wartości zwróconych produktów i korekt zmniejszających wartość zakupów.",
        "3. Próg zakupowy nie jest ograniczony czasowo i nie podlega resetowaniu na koniec roku. Wynik ustala się na podstawie dokumentów sprzedaży i rozliczeń Udostępniającego.",
        "4. Po spełnieniu warunku strony potwierdzą przeniesienie własności odrębnym pisemnym protokołem. Udostępniający zobowiązuje się do jego podpisania bez zbędnej zwłoki.",
    )),
    ("§ 5. Zakończenie współpracy", (
        "1. Przed osiągnięciem progu każda ze stron może wypowiedzieć umowę z zachowaniem 30-dniowego okresu wypowiedzenia. W razie istotnego naruszenia umowy i braku jego usunięcia w ciągu 7 dni od wezwania druga strona może rozwiązać umowę ze skutkiem natychmiastowym.",
        "2. W razie zakończenia umowy przed osiągnięciem progu Dystrybutor udostępni kompletny ekspozytor do odbioru w uzgodnionym terminie, nie później niż 14 dni od zakończenia umowy. Osiągnięcie progu przed zakończeniem umowy zachowuje prawo do przejęcia ekspozytora.",
        "3. Zwrot zostanie potwierdzony protokołem. Normalne zużycie nie stanowi podstawy do obciążenia Dystrybutora.",
    )),
    ("§ 6. Postanowienia końcowe", (
        "W sprawach nieuregulowanych stosuje się przepisy Kodeksu cywilnego. Zmiany umowy wymagają formy pisemnej. Umowę sporządzono w dwóch jednobrzmiących egzemplarzach, po jednym dla każdej ze stron.",
    )),
)


def amount(value):
    return f"{money(value):,.2f}".replace(",", " ").replace(".", ",")


def render_agreement(data, *, preview=False):
    if FONT not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(TTFont(FONT, str(ASSETS / "Carlito-Regular.ttf")))
        pdfmetrics.registerFont(TTFont(BOLD, str(ASSETS / "Carlito-Bold.ttf")))
        pdfmetrics.registerFontFamily(FONT, normal=FONT, bold=BOLD)
    width, height = A4
    margin = 56
    body_width = width - 2 * margin
    body = ParagraphStyle("Agreement", fontName=FONT, fontSize=10.4, leading=14,
                          textColor=INK, spaceAfter=5)
    heading = ParagraphStyle("AgreementSection", parent=body, fontName=BOLD,
                             textColor=BRASS, fontSize=11.8, leading=15,
                             spaceBefore=8, spaceAfter=4, keepWithNext=True)
    title = ParagraphStyle("AgreementTitle", parent=body, fontName=BOLD,
                           fontSize=20, leading=23, spaceAfter=10, keepWithNext=True)
    small = ParagraphStyle("AgreementCell", parent=body, fontSize=9, leading=12, spaceAfter=0)

    def paragraph(value, style=body):
        return Paragraph(escape(str(value)).replace("\n", "<br/>"), style)

    def field(label, value):
        visible = value if value not in (None, "") else "do uzupełnienia"
        return Paragraph(f"<b>{escape(label)}</b> {escape(str(visible)).replace(chr(10), '<br/>')}", body)

    def signatures():
        signature = Table([[paragraph("Udostępniający / podpis", small), "",
                            paragraph("Dystrybutor / podpis", small)]], colWidths=[151, 24, 151], hAlign="LEFT")
        signature.setStyle(TableStyle([
            ("LINEABOVE", (0, 0), (0, 0), .45, INK),
            ("LINEABOVE", (2, 0), (2, 0), .45, INK),
            ("LEFTPADDING", (0, 0), (-1, -1), 0),
            ("TOPPADDING", (0, 0), (-1, -1), 6),
        ]))
        return KeepTogether([Spacer(1, 21), signature])

    def section(heading_text, paragraphs):
        return [paragraph(heading_text, heading), *(paragraph(value) for value in paragraphs)]

    buffer = BytesIO()
    document = BaseDocTemplate(buffer, pagesize=A4, title="Umowa udostępnienia ekspozytora partnerskiego",
                               author="Niedźwieccy")
    logo_width = 140
    logo_height = logo_width * 297 / 529

    def page_brand(canvas, doc):
        canvas.drawImage(str(ASSETS / "niedzwieccy.jpg"), (width - logo_width) / 2,
                         height - 90, width=logo_width, height=logo_height)
        canvas.setFont(FONT, 7.6)
        canvas.setFillColor(BRASS)
        canvas.drawRightString(width - margin - 14, 25, "NIEDŹWIECCY  /  PROGRAM PARTNERSKI  •")
        canvas.setFillColor(INK)
        canvas.drawRightString(width - margin, 25, str(doc.page))
        if preview:
            canvas.setFillColor(BRASS)
            canvas.drawString(margin, 25, "PODGLĄD • DO UZUPEŁNIENIA")

    stand = data["stand"]
    def appendix_brand(canvas, doc):
        page_brand(canvas, doc)
        for flowable, y in (
            (paragraph("Załącznik nr 1 / Wykaz uchwytów", title), height - 120),
            (field("Do umowy nr", f"{data['number']}    ·    Ekspozytor nr {stand['number']}"), height - 143),
        ):
            flowable.wrap(body_width, 32)
            flowable.drawOn(canvas, margin, y)

    frames = [
        PageTemplate(id="agreement", frames=[Frame(margin, 43, body_width, height - 139,
                                                    leftPadding=0, rightPadding=0, topPadding=0, bottomPadding=0)],
                     onPage=page_brand),
        PageTemplate(id="appendix", frames=[Frame(margin, 43, body_width, height - 193,
                                                   leftPadding=0, rightPadding=0, topPadding=0, bottomPadding=0)],
                     onPage=appendix_brand),
    ]
    document.addPageTemplates(frames)
    story = [paragraph("Umowa udostępnienia ekspozytora partnerskiego", title),
             field("Nr umowy", data["number"]), field("Data i miejsce", data.get("agreement_at")),
             paragraph("§ 1. Strony umowy", heading)]
    for label, party in (("Udostępniający (marka Niedźwieccy)", data["company"]),
                         ("Dystrybutor", data["customer"])):
        story += [field(label, party.get("name")), field("Adres", party.get("address")),
                  field("NIP", party.get("nip")),
                  field("Reprezentowany przez", party.get("representative") or
                        ("" if preview else "................................................"))]
    for name, copy in TERMS[:2]:
        story.extend(section(name, copy))
    story += [PageBreak(), paragraph("Warunki współpracy i przejęcia", title)]
    for name, copy in TERMS[2:]:
        story.extend(section(name, copy))
    story += [signatures(), PageBreak(), paragraph("Protokół przekazania", title),
              field("Do umowy nr", data["number"]), field("Data przekazania", stand.get("handover_date")),
              paragraph("Dane ekspozycji", heading), field("Numer ekspozytora", stand["number"]),
              field("Miejsce ekspozycji", stand.get("location")), field("Dystrybutor", data["customer"].get("name")),
              paragraph("Przekazywane wyposażenie", heading), field("Konstrukcja ekspozytora", "1 szt.")]
    lines = sorted(data["items"], key=lambda item: item["sku"])
    qty = sum(int(item["qty"]) for item in lines)
    total = sum((money(item["value"]) * int(item["qty"]) for item in lines), money(0))
    story += [field("Uchwyty i gałki", f"{qty} szt. zgodnie z załącznikiem nr 1."),
              field("Łączna wartość ekspozycyjna uchwytów netto", f"{amount(total)} zł"),
              field("Wartość konstrukcji netto", f"{amount(stand['construction_value'])} zł"),
              paragraph("Stan techniczny i uwagi", heading),
              paragraph(data.get("condition") or "........................................................................................................................"),
              *section("Potwierdzenie odbioru", (
                  "Dystrybutor potwierdza odbiór ekspozytora wraz z wyposażeniem określonym w załączniku nr 1, z zastrzeżeniem uwag wskazanych powyżej, oraz przyjęcie warunków jego użytkowania określonych w umowie. Wskazane wartości mają charakter ewidencyjny i nie stanowią należności do zapłaty.",
              )), signatures(), NextPageTemplate("appendix"), PageBreak()]
    table_rows = [["Lp.", "Kod produktu (SKU)", "Ilość", "Wartość netto (zł)"]]
    for idx, item in enumerate(lines, start=1):
        table_rows.append([str(idx), paragraph(item["sku"], small), str(item["qty"]),
                           amount(money(item["value"]) * int(item["qty"]))])
    table_rows.append(["", "Razem", str(qty), amount(total)])
    table = LongTable(table_rows, colWidths=[32, body_width - 172, 43, 97], repeatRows=1, hAlign="LEFT")
    table.setStyle(TableStyle([
        ("FONTNAME", (0, 0), (-1, -1), FONT), ("FONTNAME", (0, 0), (-1, 0), BOLD),
        ("FONTNAME", (0, -1), (-1, -1), BOLD), ("FONTSIZE", (0, 0), (-1, -1), 9),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("ALIGN", (2, 0), (-1, -1), "RIGHT"),
        ("BACKGROUND", (0, 0), (-1, 0), TINT), ("LINEABOVE", (0, -1), (-1, -1), .6, BRASS),
        ("LINEBELOW", (0, 0), (-1, -1), .25, RULE),
        ("TOPPADDING", (0, 0), (-1, -1), 1.4), ("BOTTOMPADDING", (0, 0), (-1, -1), 1.4),
    ]))
    story += [table, Spacer(1, 9), paragraph("Parafy stron: ................................................ / ................................................", small)]
    document.build(story)
    return buffer.getvalue()
