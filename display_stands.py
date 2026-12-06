"""Warehouse display stand routes. Postgres owns durable location movements."""
from base64 import b64decode, b64encode
from contextlib import closing
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from io import BytesIO
import gzip
import json
import os
import re
from urllib.error import HTTPError
from urllib.error import URLError
from uuid import UUID, uuid4

from flask import abort, redirect, render_template, request, send_file, url_for
from PIL import Image, UnidentifiedImageError

from display_stand_pdf import COPY, TERMS, holdings, money, number, protocol_pdf
from internal_rbac import current_actor_context, require_permission
import display_stand_agreement
import remanent_sources
from order_write import selected_product_quantities
from stock_availability import read_stock_availability

MAX_FILE = 8_000_000
STATUSES = {
    "preparing": "W przygotowaniu", "ready": "Gotowy do przekazania", "assigned": "U dystrybutora",
    "returned": "Zwrócony", "service": "W serwisie", "retired": "Wycofany",
}
OPERATIONS = {
    "create": "Utworzenie", "edit": "Edycja danych", "status": "Zmiana statusu",
    "handover": "Przekazanie", "return": "Zwrot", "change": "Zmiana wyposażenia",
    "resolve": "Rozliczenie uszkodzeń lub braków",
}
FILES = {"photo", "protocol", "signed"}

def enabled(backend):
    return os.environ.get("DISPLAY_STANDS_ENABLED") == "1" and backend.supabase_enabled()


def rows(backend, table, select, **filters):
    filters.setdefault("order", "stand_id.asc,product_id.asc" if table == "display_stand_items" else "id.asc")
    return backend.supabase_select_rows(
        table, order_by="", extra_params={"select": select, **filters},
    )


def one(backend, table, select, **filters):
    result = backend.supabase_request(
        f"/rest/v1/{table}", params={"select": select, "limit": 1, **filters}, timeout=15,
    )
    return result[0] if result else None


def _error_message(exc):
    if isinstance(exc, ValueError):
        return str(exc)
    if isinstance(exc, HTTPError) and exc.code in (400, 409):
        try:
            body = exc.read()
            if exc.headers.get("Content-Encoding", "").strip().lower() == "gzip":
                body = gzip.decompress(body)
            msg = json.loads(body)
            if msg.get("code") == "P0001":
                return msg.get("message") or "Nie udało się wykonać operacji"
        except (ValueError, OSError):
            pass
    return None


def _text(form, key, *, max_length=4000, required=False):
    value = form.get(key, "").strip()
    if len(value) > max_length or (required and not value):
        raise ValueError(f"Uzupełnij poprawnie pole {key}")
    return value


def _money(form, key):
    raw = _text(form, key, max_length=13, required=True).replace(",", ".")
    if not re.fullmatch(r"[0-9]{1,10}(?:\.[0-9]{1,2})?", raw):
        raise ValueError("Wpisz poprawną kwotę PLN z maksymalnie dwoma miejscami po przecinku")
    return str(money(raw))


def _qty(form, key):
    raw = form.get(key, "").strip()
    if not raw:
        return 0
    if not re.fullmatch(r"[0-9]{1,6}", raw) or int(raw) > 100000:
        raise ValueError("Ilość musi być pełną liczbą od 0 do 100000")
    return int(raw)


def display_b2b_values(backend, product_ids=None):
    filters = {"order": "product_id.asc"}
    if product_ids is not None:
        filters["product_id"] = "in.(" + ",".join(str(pid) for pid in sorted(product_ids)) + ")"
    catalog = rows(backend, "client_stock_catalog_v", "product_id,net_price", **filters)
    values = {}
    for product in catalog:
        price = Decimal(str(product["net_price"] or 0))
        if price.is_finite() and price > 0:
            values[int(product["product_id"])] = (price * Decimal("0.70")).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP)
    return values


def display_selection(form, backend, stand_id=None):
    items = {}
    for pid, qty in selected_product_quantities(form, backend.to_int):
        items[pid] = items.get(pid, 0) + qty
    if any(qty > 100000 for qty in items.values()):
        raise ValueError("Ilość nie może przekraczać 100 000 sztuk")
    if not items:
        return []
    values = {}
    if stand_id is not None:
        existing = rows(backend, "display_stand_items", "product_id,custody_unit_value", stand_id=f"eq.{stand_id}")
        values = {int(item["product_id"]): item["custody_unit_value"] for item in existing}
    unpriced = items.keys() - values.keys()
    if unpriced:
        values.update(display_b2b_values(backend, unpriced))
    result = []
    for pid, qty in items.items():
        if pid not in values:
            raise ValueError(f"Brak ceny B2B netto dla produktu ID {pid}. Uzupełnij cennik i ponów zapis.")
        result.append(dict(product_id=pid, add=qty, value=str(money(values[pid])),
                           finish=_text(form, "finish", max_length=100),
                           spacing=_text(form, "spacing", max_length=100)))
    return result


def _signed_image_or_pdf(upload, photo=False):
    if not upload:
        raise ValueError("Wybierz plik")
    body = upload.read(MAX_FILE + 1)
    if not body or len(body) > MAX_FILE:
        raise ValueError("Maksymalny rozmiar pliku to 8 MB")
    if not photo and body.startswith(b"%PDF-"):
        from pypdf import PdfReader
        try:
            if len(PdfReader(BytesIO(body)).pages) < 1:
                raise ValueError("Pusty PDF")
        except Exception as exc:
            raise ValueError("Plik nie jest poprawnym PDF") from exc
        return "application/pdf", body
    try:
        with Image.open(BytesIO(body)) as img:
            mime = {"PNG": "image/png", "JPEG": "image/jpeg"}.get(img.format)
            if mime is None or img.width * img.height > 25_000_000:
                raise ValueError("Wybierz zdjęcie JPG lub PNG do 25 megapikseli")
            img.verify()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise ValueError("Plik nie jest poprawnym zdjęciem JPG lub PNG") from exc
    return mime, body


def _persist_file(backend, *, stand_id, event_id, kind, mime, body, replace=False):
    actor = current_actor_context()
    if len(body) > MAX_FILE:
        raise ValueError("Plik przekracza dopuszczalny rozmiar")
    payload = dict(stand_id=stand_id, event_id=event_id, kind=kind, mime=mime,
                   body=b64encode(body).decode(), actor_id=actor.actor_id)
    try:
        result = backend.supabase_request("/rest/v1/display_stand_files", method="POST",
                                          payload=payload, prefer="return=minimal", timeout=30)
    except HTTPError as exc:
        if exc.code != 409:
            raise
        filters = {"stand_id": f"eq.{stand_id}", "kind": f"eq.{kind}",
                   "event_id": "is.null" if event_id is None else f"eq.{event_id}"}
        existing = one(backend, "display_stand_files", "id,mime,body", **filters)
        if not existing:
            raise
        if replace:
            backend.supabase_request("/rest/v1/display_stand_files", method="PATCH",
                params={"id": f"eq.{existing['id']}"}, payload=payload, prefer="return=minimal", timeout=30)
        elif kind == "signed" and (existing["mime"] != mime or existing["body"] != payload["body"]):
            raise ValueError("Ten protokół ma już podpisany załącznik")
        return existing
    return result


def value_owned_stock(balances, sources):
    """Value each SKU once using its main and display quantities at the same instant."""
    main = display = Decimal(0)
    unknown = 0
    for row in balances:
        main_qty, display_qty = row["main_qty"], row["display_qty"]
        if main_qty == display_qty == 0:
            continue
        estimate = sources.get(row["product_id"], {})
        units = sum(estimate.get(k, 0) for k in ("opening_quantity", "history_quantity", "receipt_quantity"))
        if units <= 0 or estimate.get("problems") or sources.get(None, {}).get("problems"):
            unknown += 1
            continue
        unit_cost = (estimate.get("opening_value", 0) + estimate.get("purchase_value", 0)) / Decimal(units)
        main += unit_cost * main_qty
        display += unit_cost * display_qty
    return dict(main=money(main), displays=money(display), total=money(main + display), unknown=unknown)


def _valuation(backend):
    balances = backend.supabase_request("/rest/v1/rpc/display_stand_owned_balances",
        method="POST", payload={}, timeout=20)
    today = backend.app_now().date()
    with closing(backend.conn()) as db:
        source = remanent_sources.valuation(db, today.year, today.isoformat(), "landed_cost")
    return value_owned_stock(balances, source)


def register_routes(app, backend):
    @app.before_request
    def require_display_storage():
        if request.endpoint and request.endpoint.startswith("display_stand") and not enabled(backend):
            abort(404)

    @app.context_processor
    def display_stands_nav():
        if not enabled(backend):
            return dict(can_view_displays=False)
        actor = current_actor_context()
        return dict(can_view_displays=bool(actor and actor.permission_decision("inventory.read") == "ALLOW"))

    def page(section, **kwargs):
        actor = current_actor_context()
        context = dict(title="Ekspozytory", section=section, statuses=STATUSES, operations=OPERATIONS,
                       number=number, money=money, holdings=holdings, terms=TERMS,
                       languages=COPY, token=lambda: str(uuid4()), today=backend.app_now().date().isoformat(),
                       can_edit=enabled(backend) and actor.permission_decision("inventory.display_stands_manage") == "ALLOW",
                       can_manage_files=enabled(backend) and actor.permission_decision("inventory.assets_manage") == "ALLOW")
        return render_template("display_stands.html", **context, **kwargs)

    def options(existing=()):
        values = display_b2b_values(backend)
        values.update({int(item["product_id"]): item["custody_unit_value"] for item in existing})
        with closing(backend.conn()) as db:
            available = {row["id"]: row["available_qty"] for row in read_stock_availability(db)}
            return [{**dict(row), "available_qty": available.get(row["id"], "-"),
                     "display_unit_value": values.get(row["id"])} for row in db.execute("""
                SELECT p.id,p.sku,p.model,p.name,a.image_id
                FROM products p LEFT JOIN product_image_assignments a ON a.product_id=p.id
                WHERE COALESCE(p.archived,0)=0 ORDER BY p.model,p.sku
            """)]

    def stand_or_404(stand_id):
        stand = one(backend, "display_stands", "*", id=f"eq.{stand_id}")
        if stand is None:
            abort(404)
        return stand

    def event_or_404(stand_id, event_id):
        ev = one(backend, "display_stand_events", "id,document_type,snapshot",
                 id=f"eq.{event_id}", stand_id=f"eq.{stand_id}")
        if not ev or not ev["document_type"]:
            abort(404)
        return ev

    @app.get("/ekspozytory")
    @require_permission("inventory.read")
    def display_stands_index():
        stands = rows(backend, "display_stands", "*,customers(name)", order="id.desc")
        items = rows(backend, "display_stand_items", "stand_id,product_id,mounted,damaged,missing,custody_unit_value")
        handovers = rows(backend, "display_stand_events",
                         "id,stand_id,document_type", document_type="eq.handover")
        signed = {f["event_id"] for f in rows(backend, "display_stand_files", "event_id", kind="eq.signed")}
        return page("index", stands=stands, items=items, stock_value=_valuation(backend),
                    missing_signatures=[x for x in handovers if x["id"] not in signed])

    @app.get("/ekspozytory/<int:stand_id>")
    @require_permission("inventory.read")
    def display_stand_detail(stand_id):
        stand = stand_or_404(stand_id)
        contents = backend.supabase_request("/rest/v1/rpc/display_stand_contents",
            method="POST", payload={"p_stand": stand_id}, timeout=15)
        events = rows(backend, "display_stand_events",
            "id,operation,actor_id,created_at,document_type,snapshot",
            stand_id=f"eq.{stand_id}", operation="neq.agreement", order="id.desc")
        can_read_agreements = current_actor_context().permission_decision("customers.read") == "ALLOW"
        agreements = rows(backend, "display_stand_events", "id,created_at,snapshot",
                          stand_id=f"eq.{stand_id}", operation="eq.agreement", order="id.desc") if can_read_agreements else []
        files = rows(backend, "display_stand_files", "event_id,kind,id", stand_id=f"eq.{stand_id}")
        catalog = options(contents)
        images = {p["id"]: p["image_id"] for p in catalog}
        customers = rows(backend, "customers", "id,name,address,language", order="name.asc")
        return page("detail", stand=stand, contents=contents, catalog=catalog, images=images,
                    events=events, files=files, customers=customers, products=catalog,
                    can_read_agreements=can_read_agreements, agreements=agreements)

    @app.get("/klienci/<int:customer_id>/ekspozytory")
    @require_permission("customers.read")
    @require_permission("inventory.read")
    def display_stand_customer(customer_id):
        customer = one(backend, "customers", "id,name", id=f"eq.{customer_id}")
        if not customer:
            abort(404)
        stands = rows(backend, "display_stands", "*", customer_id=f"eq.{customer_id}", order="id.desc")
        events = rows(backend, "display_stand_events", "id,stand_id,operation,document_type,created_at,snapshot",
                      customer_id=f"eq.{customer_id}", document_type="not.is.null", order="id.desc")
        return page("customer", customer=customer, stands=stands, events=events, products=options())

    @app.post("/ekspozytory/zapis")
    @require_permission("inventory.display_stands_manage")
    def display_stand_write():
        form = request.form
        stand_id = None
        try:
            operation = _text(form, "operation", required=True, max_length=20)
            request_id = str(UUID(form.get("request_id", "")))
            stand_id = int(form["stand_id"]) if form.get("stand_id") else None
            version = int(form["version"]) if stand_id else None
            data = {}
            if operation in ("create", "edit"):
                data.update(name=_text(form, "name", max_length=160, required=True),
                            description=_text(form, "description"), notes=_text(form, "notes"),
                            construction_value=_money(form, "construction_value"))
                if operation == "create" and form.get("copy_from"):
                    data["copy_from"] = int(form["copy_from"])
                if operation == "create" and form.get("customer_id"):
                    if current_actor_context().permission_decision("customers.read") != "ALLOW":
                        abort(403)
                    data["customer_id"] = int(form["customer_id"])
                    data["items"] = display_selection(form, backend)
            elif operation == "status":
                data["status"] = _text(form, "status", max_length=20, required=True)
            elif operation in ("handover", "change", "return", "resolve"):
                language = backend.normalize_client_language(form.get("language"))
                data.update(date=date.fromisoformat(form.get("date", "")).isoformat(),
                            place=_text(form, "place", required=True, max_length=300),
                            condition=_text(form, "condition", required=True),
                            note=_text(form, "note"), language=language)
                if operation == "handover":
                    data.update(customer_id=int(form.get("customer_id", "")),
                        location=_text(form, "location", required=True),
                        country=_text(form, "country", required=True, max_length=2).upper(),
                        complete=form.get("complete", ""), terms=_text(form, "terms", required=True, max_length=10000))
                else:
                    movement = []
                    for pid in form.getlist("existing_product"):
                        if not pid.isdecimal():
                            raise ValueError("Nieprawidłowy identyfikator produktu")
                        entry = {k: _qty(form, f"{k}_{pid}") for k in ("good", "damaged", "missing")}
                        if any(entry.values()):
                            movement.append(dict(entry, product_id=int(pid)))
                    if operation == "change":
                        movement.extend(display_selection(form, backend, stand_id))
                    data["items"] = movement
            else:
                raise ValueError("Nieznana operacja")
            actor = current_actor_context()
            result = backend.supabase_request("/rest/v1/rpc/display_stand_write", method="POST",
                payload=dict(p_request=request_id, p_actor=actor.actor_id, p_stand=stand_id,
                             p_version=version, p_operation=operation, p_data=data), timeout=25)
            stand_id = int(result["stand_id"])
            if result.get("reservation_order_id"):
                order_id = f'eq.{int(result["reservation_order_id"])}'
                backend.pull_shared_tables_from_supabase(
                    force=True, delete_missing=False, tables=[("orders", "id"), ("order_items", "id")],
                    filters={"orders": {"id": order_id}, "order_items": {"order_id": order_id}},
                )
            if result["document_type"]:
                return redirect(url_for("display_stand_file", stand_id=stand_id,
                                        event_id=result["event_id"], kind="protocol"))
            return redirect(url_for("display_stand_detail", stand_id=stand_id))
        except (TypeError, ValueError, URLError, TimeoutError) as exc:
            msg = _error_message(exc)
            if msg:
                return page("error", message=msg, stand_id=stand_id), 409
            app.logger.exception("DISPLAY_STAND_WRITE_FAILED stand_id=%s", stand_id)
            return page("error", message="Nie potwierdzono operacji w Supabase", stand_id=stand_id,
                        retry_fields=[(key,value) for key,value in form.items(multi=True) if key!="csrf_token"]), 503

    @app.post("/ekspozytory/<int:stand_id>/plik")
    @require_permission("inventory.assets_manage")
    def display_stand_upload(stand_id):
        stand_or_404(stand_id)
        kind = request.form.get("kind")
        if kind not in {"photo", "signed"}:
            abort(400)
        event_id = None if kind == "photo" else request.form.get("event_id", type=int)
        if kind == "signed":
            if event_id is None:
                abort(400)
            event_or_404(stand_id, event_id)
            if not one(backend, "display_stand_files", "id", stand_id=f"eq.{stand_id}",
                       event_id=f"eq.{event_id}", kind="eq.protocol"):
                return page("error", message="Najpierw pobierz wygenerowany protokół", stand_id=stand_id), 409
        try:
            mime, body = _signed_image_or_pdf(request.files.get("document"), photo=kind == "photo")
            _persist_file(backend, stand_id=stand_id, event_id=event_id,
                          kind=kind, mime=mime, body=body, replace=kind == "photo")
        except ValueError as exc:
            return page("error", message=str(exc), stand_id=stand_id), 400
        return redirect(url_for("display_stand_detail", stand_id=stand_id))

    @app.get("/ekspozytory/<int:stand_id>/plik/<kind>")
    @require_permission("inventory.read")
    def display_stand_file(stand_id, kind):
        if kind not in FILES:
            abort(404)
        event_id = request.args.get("event_id", type=int)
        if (event_id is None) != (kind == "photo"):
            abort(404)
        filters = {"stand_id": f"eq.{stand_id}", "kind": f"eq.{kind}",
                   "event_id": "is.null" if event_id is None else f"eq.{event_id}"}
        record = one(backend, "display_stand_files", "mime,body", **filters)
        if not record and kind == "protocol":
            ev = event_or_404(stand_id, event_id)
            snap = ev["snapshot"]
            body = protocol_pdf(ev["document_type"], event_id, snap, snap["details"]["language"],
                                backend.find_logo_path())
            cached = _persist_file(backend, stand_id=stand_id, event_id=event_id,
                                   kind=kind, mime="application/pdf", body=body)
            record = cached or dict(body=b64encode(body).decode(), mime="application/pdf")
        if not record:
            abort(404)
        extension = {"application/pdf": "pdf", "image/jpeg": "jpg", "image/png": "png"}[record["mime"]]
        label = number("PEXP", event_id) if event_id else number("EXP", stand_id)
        response = send_file(BytesIO(b64decode(record["body"], validate=True)), mimetype=record["mime"],
                             as_attachment=kind != "photo", download_name=f"{label}-{kind}.{extension}")
        response.headers["Cache-Control"] = "private, no-store"
        return response

    display_stand_agreement.register_routes(app, backend, one, stand_or_404)
