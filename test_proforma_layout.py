"""Foreign proforma layout and shipping on an isolated local order."""

import io
import re
from pathlib import Path

import pytest
from pypdf import PdfReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont

from proforma_module import generate_proforma_pdf
from test_order_view_availability import order_view_db


ROOT = Path(__file__).resolve().parent
IBAN = "DE89 3704 0044 0532 0130 00"  # Public example, no customer data.


@pytest.fixture(scope="module")
def fonts():
    for name, file in (("TestProforma", "regular.ttf"), ("TestProformaBold", "bold.ttf")):
        pdfmetrics.registerFont(TTFont(name, str(ROOT / file)))
    return {"pdf_font": "TestProforma", "pdf_font_bold": "TestProformaBold"}


def render(fonts, language, items):
    order = {
        "id": 1203, "created_at": "2026-12-30 14:25:00", "shipping_cost_eur": "12.50",
        "customer_name": "Möbelbeispiel GmbH", "customer_tax_no": "DE000000000",
        "customer_address": "Beispielstraße 23\r\n\r\n50667 Köln",
    }
    company = {
        **fonts, "company_name": "Pracownia Łódź", "bank_account": "DOMESTIC-ACCOUNT",
        "address": "ul. Gęślarska 5\r\n90-001 Łódź",
    }
    pdf, filename = generate_proforma_pdf(
        order, items, company, language=language, iban=IBAN, bic="TESTDEFF",
        bank_name="Example Bank", logo_path=str(ROOT / "logo.png"),
    )
    pages = [page.extract_text() for page in PdfReader(pdf).pages]
    return filename, pages


@pytest.mark.parametrize("language,title,shipping", [
    ("de", "Proformarechnung", "Versandkosten"),
    ("en", "Proforma invoice", "Shipping"),
    ("es", "Factura proforma", "Transporte"),
    ("it", "Fattura proforma", "Spedizione"),
])
def test_proforma_preserves_foreign_terms_and_addresses(fonts, language, title, shipping):
    filename, pages = render(fonts, language, [
        {"sku": "PF-001", "model": "Łącznik", "qty": 2, "unit_net_price": "10.20"},
        {"sku": "PF-002", "model": "Dąb", "qty": 3, "net_price": "2.50"},
    ])
    assert filename == f"{title.replace(' ', '_')}_PRO-{language.upper()}_1203_12_2026.pdf"
    assert len(pages) == 1
    text = pages[0]
    normalized = " ".join(text.split()).casefold()
    for expected in (title, shipping, f"PRO-{language.upper()}/1203/12/2026",
                     "30.12.2026", "06.01.2027", "27,90 EUR", "12,50 EUR", "40,40 EUR",
                     IBAN, "TESTDEFF", "Example Bank", "Möbelbeispiel GmbH", "DE000000000",
                     "Pracownia Łódź", "Łącznik", "Dąb"):
        assert expected.casefold() in normalized
    assert "DOMESTIC-ACCOUNT" not in text
    assert not any(char in text for char in ("\x00", "\ufffd", "□", "■"))
    for street, city in (("Beispielstraße 23", "50667 Köln"), ("Gęślarska 5", "90-001 Łódź")):
        assert street.casefold() in normalized and city.casefold() in normalized
        assert not any(street.casefold() in line and city.casefold() in line
                       for line in text.casefold().splitlines())


def test_many_items_keep_all_skus_in_order_and_one_final_total(fonts):
    items = [
        {"sku": f"PF-BB-{i:04d}", "model": "Próbka", "qty": 2, "unit_net_price": "1.50"}
        for i in range(1, 86)
    ]
    _, pages = render(fonts, "de", items)
    assert len(pages) > 1
    assert all("PF-BB-" in page for page in pages)
    text = "\n".join(pages)
    assert re.findall(r"PF-BB-\d{4}", text) == [item["sku"] for item in items]
    assert "255,00 EUR" in " ".join(text.split())
    assert " ".join(text.split()).count("267,50 EUR") == 1
    assert "267,50 EUR" in " ".join(pages[-1].split())


def test_eur_transport_in_documents_and_no_duplicate_form(order_view_db, monkeypatch):
    import app as backend
    from contextlib import closing

    monkeypatch.setenv('FOREIGN_INVOICE_IBAN', IBAN.replace(' ', ''))
    monkeypatch.setenv('FOREIGN_INVOICE_BIC', 'TESTDEFF')
    monkeypatch.setenv('FOREIGN_INVOICE_BANK', 'Example Bank')
    monkeypatch.setattr(backend, '_client_profile_for_email', lambda *args: {'language': 'de', 'nip': 'DE000000000'})
    with closing(backend.conn()) as db:
        db.execute("""INSERT INTO orders(id,order_no,customer_name,status,created_at,currency,shipping_cost_eur)
                      VALUES(1,'ZAM-1','Test','packed_partial',?,'EUR',0)""", (backend.now_iso(),))
        db.execute("""INSERT INTO products(id,sku,model,name,created_at)
                      VALUES(1,'PF-001','Sample','Sample',?)""", (backend.now_iso(),))
        db.execute("INSERT INTO stock(product_id,qty) VALUES(1,2)")
        db.execute("""INSERT INTO order_items(id,order_id,product_id,sku,qty,unit_net_price,unit_gross_price,currency,created_at)
                      VALUES(1,1,1,'PF-001',2,23,23,'EUR',?)""", (backend.now_iso(),))
        db.commit()
    with order_view_db.session_transaction() as session:
        session.update(admin_authenticated=True, csrf_token='test')
    response = order_view_db.get("/orders/1")
    assert response.status_code == 200
    page = response.get_data(as_text=True)
    assert page.count('name="shipping_cost_eur"') == 1
    assert page.index('>Dokumenty<') < page.index('Koszt transportu (EUR)') < page.index('Więcej opcji')
    form = page.split('id="proforma-eur"', 1)[1].split("</form>", 1)[0]
    assert 'action="/orders/1/proforma"' in form and 'value="0,00"' in form
    assert 'name="csrf_token"' in form and 'href="#proforma-transport"' in page
    response = order_view_db.post('/orders/1/proforma', data={'shipping_cost_eur': '12,50', 'csrf_token': 'test'})
    assert response.status_code == 200 and response.mimetype == 'application/pdf'
    pdf_text = PdfReader(io.BytesIO(response.data)).pages[0].extract_text()
    assert 'Versandkosten' in pdf_text and '58,50 EUR' in pdf_text
    assert 'value="12,50"' in order_view_db.get('/orders/1').get_data(as_text=True)
    invoice = order_view_db.get('/orders/1/invoice')
    assert invoice.status_code == 200
    assert re.search(r'name="shipping_cost_eur"[^>]*value="12\.50"', invoice.get_data(as_text=True))
    with closing(backend.conn()) as db:
        db.execute("UPDATE orders SET currency='PLN' WHERE id=1")
        db.commit()
    pln = order_view_db.get("/orders/1")
    assert pln.status_code == 200 and 'name="shipping_cost_eur"' not in pln.get_data(as_text=True)
