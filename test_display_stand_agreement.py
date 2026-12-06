from datetime import datetime
from io import BytesIO
from types import SimpleNamespace
from urllib.error import URLError
from uuid import uuid4

from flask import Flask
from jinja2 import ChoiceLoader, DictLoader
from pypdf import PdfReader

import internal_rbac
from display_stand_agreement import register_routes
from internal_rbac import ActorContext


def test_agreement_archives_exact_pdf_and_only_writes_a_document(monkeypatch):
    stand = dict(id=2, customer_id=5, construction_value="2000.00", location="", handed_on=None, version=1)
    lines = [
        dict(sku=f"SKU-{index:03d}", mounted=1, custody_unit_value="35.00", purchase_cost="9876.54")
        for index in range(1, 71)
    ]
    archive = []
    calls = []

    def one(backend, table, select, **filters):
        if table == "company_profile":
            return dict(company_name="Przedsiębiorstwo Łódź", address="Łódzka 20", nip="1111111111")
        if table == "customers":
            return dict(name="Dystrybutor Żółć", address="Zażółć 15", nip="2222222222")
        if table == "display_stand_events":
            return next((row for row in archive
                         if all(f"eq.{row[key]}" == value for key, value in filters.items())), None)
        raise AssertionError(table)

    def cloud(path, method, payload, **kwargs):
        calls.append(path)
        if path.endswith("/display_stand_contents"):
            return lines
        assert path == "/rest/v1/display_stand_events" and method == "POST"
        assert payload["operation"] == "agreement" and payload["stand_id"] == 2
        assert payload["customer_id"] == 5 and "document_type" not in payload
        archive.append(dict(payload, id=len(archive) + 1))
        if len(archive) == 1:
            raise URLError("Simulated response loss after acceptance")
        return [{"id": archive[-1]["id"]}]

    app = Flask(__name__, template_folder="templates")
    app.jinja_loader = ChoiceLoader([
        DictLoader({"base.html": "{% block content %}{% endblock %}"}), app.jinja_loader,
    ])
    app.add_url_rule("/ekspozytory/<int:stand_id>", "display_stand_detail", lambda stand_id: "")
    register_routes(app, SimpleNamespace(supabase_request=cloud, app_now=lambda: datetime(2026, 12, 6)),
                    one, lambda stand_id: stand)
    actor = ActorContext(str(uuid4()), "HUMAN", "Właściciel",
                         effective_permissions=frozenset({"inventory.read", "customers.read", "inventory.display_stands_manage"}))
    monkeypatch.setattr(internal_rbac, "current_actor_context", lambda: actor)
    monkeypatch.setattr("display_stand_agreement.current_actor_context", lambda: actor)
    client = app.test_client()
    form_url = "/ekspozytory/2/umowa"
    initial = client.get(form_url).get_data(as_text=True)
    assert "Przedsiębiorstwo Łódź" in initial and "Dystrybutor Żółć" in initial
    assert 'name="handover_date" type="date" maxlength="180" value="" required' in initial

    form = dict(request_id=str(uuid4()), agreement_date="2026-12-06", agreement_place="Szydłów",
                handover_date="2026-12-07", location="Kielce, Zapolskiej 5", condition="Sprawny",
                company_name="Przedsiębiorstwo Łódź", company_address="Łódzka 20",
                company_nip="1111111111", company_representative="Jan Żółć",
                customer_name="Dystrybutor Żółć", customer_address="Zażółć 15", customer_nip="2222222222")
    assert client.post(form_url, data=dict(form, company_representative="")).status_code == 400
    assert not archive and not calls
    issued = client.post(form_url, data=form)
    assert issued.status_code == 303 and len(archive) == 1
    pdf = client.get(issued.location)
    assert pdf.status_code == 200 and pdf.headers["Cache-Control"] == "private, no-store"
    pages = PdfReader(BytesIO(pdf.data)).pages
    text = "\n".join(page.extract_text() for page in pages)
    assert len(pages) == 5
    assert text.count("Kod produktu (SKU)") == 2
    assert all(value in text for value in ("20 000,00", "2 450,00", "70 szt.", "SKU-070", "Jan Żółć"))
    assert "9876.54" not in text and "1 715,00" not in text
    lines[0]["custody_unit_value"] = "500.01"
    assert client.post(form_url, data=dict(form, location="Zmieniono")).location == issued.location
    assert client.get(issued.location).data == pdf.data
    regenerated = client.post(form_url, data=dict(form, request_id=str(uuid4())))
    assert regenerated.status_code == 303 and regenerated.location != issued.location
    assert len(archive) == 2 and client.get(regenerated.location).data != pdf.data
    assert client.get(issued.location).data == pdf.data
    assert client.get(issued.location.replace("/2/", "/3/")).status_code == 404
    assert calls == ["/rest/v1/rpc/display_stand_contents", "/rest/v1/display_stand_events"] * 2
