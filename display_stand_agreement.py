"""Create and archive immutable agreements without executing a stock operation."""
from base64 import b32encode, b64decode, b64encode
from datetime import date
from io import BytesIO
from urllib.error import URLError
from uuid import UUID, uuid4

from flask import abort, redirect, render_template, request, send_file, url_for

from display_stand_agreement_pdf import render_agreement
from display_stand_pdf import number
from internal_rbac import current_actor_context, require_permission


OPERATION = "agreement"
FIELDS = {
    "company_name": "Pełna nazwa prawna udostępniającego",
    "company_address": "Adres udostępniającego",
    "company_nip": "NIP udostępniającego",
    "company_representative": "Reprezentant udostępniającego",
    "customer_name": "Pełna nazwa prawna dystrybutora",
    "customer_address": "Adres dystrybutora",
    "customer_nip": "NIP dystrybutora",
    "customer_representative": "Reprezentant dystrybutora",
    "agreement_date": "Data zawarcia umowy",
    "agreement_place": "Miejsce zawarcia umowy",
    "handover_date": "Data przekazania",
    "location": "Miejsce ekspozycji",
    "condition": "Stan techniczny i uwagi",
}
OPTIONAL = {"customer_representative", "condition"}
DATE_FIELDS = {"agreement_date", "handover_date"}
LONG_FIELDS = {"company_address", "customer_address", "location", "condition"}
NIP_FIELDS = {"company_nip", "customer_nip"}


def agreement_number(request_id, agreement_date, stand_id):
    unique = b32encode(request_id.bytes).decode("ascii").rstrip("=")
    return f"UEXP-{agreement_date[:4]}-{stand_id:04d}-{unique}"


def register_routes(app, backend, one, stand_or_404):
    def archived(stand_id, **filters):
        return one(backend, "display_stand_events", "id,snapshot,request_data",
                   stand_id=f"eq.{stand_id}", operation=f"eq.{OPERATION}", **filters)

    def download_url(stand_id, event_id):
        return url_for("display_stand_agreement_file", stand_id=stand_id, event_id=event_id)

    def defaults(stand):
        company = one(backend, "company_profile", "company_name,address,nip", id="eq.1") or {}
        customer_id = stand.get("customer_id")
        customer = (one(backend, "customers", "name,address,nip", id=f"eq.{customer_id}") or {}) if customer_id else {}
        previous = {}
        if customer_id and stand.get("handed_on"):
            event = one(backend, "display_stand_events", "snapshot", stand_id=f"eq.{stand['id']}",
                        customer_id=f"eq.{customer_id}", operation="eq.handover", order="id.desc") or {}
            previous = (event.get("snapshot") or {}).get("details") or {}
        details = "\n".join(previous[key] for key in ("condition", "note") if previous.get(key))
        return dict(company_name=company.get("company_name"), company_address=company.get("address"),
                    company_nip=company.get("nip"), customer_name=customer.get("name"),
                    customer_address=customer.get("address"), customer_nip=customer.get("nip"),
                    agreement_date=backend.app_now().date().isoformat(),
                    handover_date=stand.get("handed_on"), location=stand.get("location"), condition=details)

    def agreement_form(stand, values, request_id, message=None):
        return render_template("display_stand_agreement.html", title="Umowa ekspozytora", stand=stand,
                               stand_number=number("EXP", stand["id"]), fields=FIELDS, optional=OPTIONAL,
                               dates=DATE_FIELDS, long_fields=LONG_FIELDS, values=values,
                               request_id=request_id, message=message)

    @app.get("/ekspozytory/<int:stand_id>/umowa")
    @require_permission("inventory.read")
    @require_permission("customers.read")
    @require_permission("inventory.display_stands_manage")
    def display_stand_agreement_form(stand_id):
        stand = stand_or_404(stand_id)
        return agreement_form(stand, defaults(stand), uuid4())

    @app.post("/ekspozytory/<int:stand_id>/umowa")
    @require_permission("inventory.read")
    @require_permission("customers.read")
    @require_permission("inventory.display_stands_manage")
    def display_stand_agreement_create(stand_id):
        stand = stand_or_404(stand_id)
        try:
            request_id = UUID(request.form.get("request_id", ""))
        except ValueError:
            abort(400)
        existing = archived(stand_id, request_id=f"eq.{request_id}")
        if existing:
            return redirect(download_url(stand_id, existing["id"]), code=303)
        values = {key: request.form.get(key, "").strip() for key in FIELDS}
        for key, label in FIELDS.items():
            limit = 750 if key == "condition" else 350 if key in LONG_FIELDS else 180
            value = values[key]
            if (not value and key not in OPTIONAL) or len(value) > limit:
                return agreement_form(stand, values, request_id, f"Uzupełnij pole „{label}” (maks. {limit} znaków)."), 400
            if key in DATE_FIELDS:
                try:
                    values[key] = date.fromisoformat(value).isoformat()
                except ValueError:
                    return agreement_form(stand, values, request_id, f"Wpisz prawidłową datę w polu „{label}”."), 400
            if key in NIP_FIELDS and not any(char.isdecimal() for char in value):
                return agreement_form(stand, values, request_id, f"Wpisz prawidłowy identyfikator w polu „{label}”."), 400
        contents = backend.supabase_request("/rest/v1/rpc/display_stand_contents", method="POST",
                                            payload={"p_stand": stand_id}, timeout=15)
        if stand_or_404(stand_id)["version"] != stand["version"]:
            return agreement_form(stand, values, request_id,
                                  "W trakcie odczytu zmienił się ekspozytor. Ponów generowanie dokumentu."), 409
        items = [dict(sku=line["sku"], qty=int(line["mounted"]), value=str(line["custody_unit_value"]))
                 for line in contents if int(line["mounted"]) > 0]
        if not items:
            return agreement_form(stand, values, request_id, "Dodaj wyposażenie przed wygenerowaniem umowy."), 409
        parties = {
            who: {key: values[f"{who}_{key}"] for key in ("name", "address", "nip", "representative")}
            for who in ("company", "customer")
        }
        doc_number = agreement_number(request_id, values["agreement_date"], stand_id)
        snapshot = dict(number=doc_number, agreement_at=f"{values['agreement_date']}, {values['agreement_place']}",
                        stand=dict(number=number("EXP", stand_id), construction_value=str(stand["construction_value"]),
                                   location=values["location"], handover_date=values["handover_date"]),
                        condition=values["condition"], items=items, **parties)
        pdf = render_agreement(snapshot)
        if len(pdf) > 8_000_000:
            return agreement_form(stand, values, request_id, "Wygenerowany dokument przekracza 8 MB."), 409
        # One insert freezes the complete document. The database grants no update or delete on these events.
        payload = dict(stand_id=stand_id, customer_id=stand.get("customer_id"),
                       request_id=str(request_id), actor_id=current_actor_context().actor_id,
                       operation=OPERATION, request_data={"pdf": b64encode(pdf).decode("ascii")},
                       snapshot={"number": doc_number})
        try:
            events = backend.supabase_request("/rest/v1/display_stand_events", method="POST",
                                              params={"select": "id"}, payload=payload,
                                              prefer="return=representation", timeout=30)
            event = events[0] if isinstance(events, list) and events else None
        except (URLError, TimeoutError):
            event = None
        if not event:
            try:
                event = archived(stand_id, request_id=f"eq.{request_id}")
            except (URLError, TimeoutError):
                event = None
        if not event:
            return agreement_form(stand, values, request_id, "Nie potwierdzono archiwizacji umowy. Ponów zapis."), 503
        return redirect(download_url(stand_id, event["id"]), code=303)

    @app.get("/ekspozytory/<int:stand_id>/umowa/<int:event_id>/pdf")
    @require_permission("inventory.read")
    @require_permission("customers.read")
    def display_stand_agreement_file(stand_id, event_id):
        event = archived(stand_id, id=f"eq.{event_id}")
        if not event:
            abort(404)
        response = send_file(BytesIO(b64decode(event["request_data"]["pdf"], validate=True)),
                             mimetype="application/pdf", as_attachment=True,
                             download_name=f"{event['snapshot']['number']}.pdf")
        response.headers["Cache-Control"] = "private, no-store"
        return response
