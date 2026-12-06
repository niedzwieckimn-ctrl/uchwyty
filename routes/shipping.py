"""Mechanically extracted Flask routes; business logic is unchanged."""
import inpost_tracking

from stock_availability import display_reserved_quantities


def register_routes(context):
    globals().update(context)

    def warehouse_sample(order_id, order=None):
        from types import SimpleNamespace
        from architect_sample_shipping import linked_sample
        return linked_sample(SimpleNamespace(conn=conn,supabase_request=supabase_request),order_id,order)


    def saved_inpost_result(saved, order_id):
        if (not saved or saved.get('state') != 'SUCCESS'
                or order_id not in saved.get('payload', {}).get('order_ids', [])):
            return {}
        result = saved.get('provider_json') or {}
        if isinstance(result, str):
            result = json.loads(result)
        return result if isinstance(result, dict) and norm(result.get('id')) else {}


    def persist_inpost_result(package_ids, shipment_id, tracking_number, *, enqueue_pickup=True, parcel_count=1):
        c = conn()
        try:
            placeholders = ",".join(["?"] * len(package_ids))
            c.execute(
                f"""UPDATE orders SET inpost_shipment_id=?, inpost_label_format='pdf',
                    tracking_no=CASE WHEN ?<>'' THEN ? ELSE tracking_no END, carrier='inpost'
                    WHERE id IN ({placeholders})""",
                (shipment_id, tracking_number, tracking_number, *package_ids),
            )
            c.commit()
        finally:
            c.close()
        try:
            if enqueue_pickup:
                enqueue_automatic_inpost_pickup(shipment_id, parcel_count=parcel_count)
        except Exception:
            app.logger.exception("Etykieta utworzona, ale kolejka podjazdu wymaga sprawdzenia")
        if supabase_enabled():
            try:
                sync_local_rows_to_supabase("orders", "id", package_ids)
            except Exception as exc:
                # Przesyłka w InPost już istnieje. Błąd synchronizacji
                # nie może ukryć identyfikatora ani prowokować ponownego
                # utworzenia płatnej przesyłki.
                app.logger.exception("Przesyłka InPost %s utworzona, ale synchronizacja zamówień nie powiodła się: %s", shipment_id, exc)

    @app.post("/webhooks/inpost")
    def inpost_tracking_webhook():
        if not _rate_limit("inpost_webhook", 240, 60):
            return jsonify(ok=False, error="rate_limit"), 429
        data = request.get_json(silent=True) or {}
        payload = data.get("payload") if isinstance(data.get("payload"), dict) else data
        nested_shipment = payload.get("shipment") if isinstance(payload.get("shipment"), dict) else {}
        shipment_id = norm(
            payload.get("shipment_id") or payload.get("shipmentId")
            or nested_shipment.get("id") or data.get("shipment_id")
        )
        tracking_no = re.sub(r"\s+", "", norm(
            payload.get("tracking_number") or payload.get("trackingNumber")
            or data.get("tracking_number") or data.get("trackingNumber")
        ))
        maybe_pull_shared_from_supabase(force=True)
        c = conn()
        try:
            cur = c.cursor()
            row = None
            if shipment_id:
                row = cur.execute(
                    "SELECT * FROM orders WHERE inpost_shipment_id=? ORDER BY id LIMIT 1",
                    (shipment_id,),
                ).fetchone()
            if not row and tracking_no:
                row = cur.execute(
                    "SELECT * FROM orders WHERE REPLACE(COALESCE(tracking_no,''),' ','')=? ORDER BY id LIMIT 1",
                    (tracking_no,),
                ).fetchone()
            if not row:
                # Nieznane zdarzenie potwierdzamy, ale nie dotykamy zamówień.
                return jsonify(ok=True, ignored="shipment_not_found")
            order = dict(row)
            authoritative_id = norm(order.get("inpost_shipment_id"))
            try:
                remote_shipment = inpost_get_shipment(authoritative_id)
            except Exception as exc:
                app.logger.warning("Webhook InPost: nie udało się potwierdzić przesyłki %s: %s", authoritative_id, exc)
                return jsonify(ok=False, error="inpost_verification_failed"), 503
            # eventCode jest tylko wskazówką. Decyzję podejmujemy wyłącznie na
            # podstawie statusu ponownie pobranego z uwierzytelnionego API.
        finally:
            c.close()
        result = apply_verified_inpost_status(order, remote_shipment)
        return jsonify(result), (200 if result.get("ok") else 503)


    def order_inpost_create_service(order_id, *, request, session=None, structured=False, receiver_override=None):
        # Po utworzeniu przesyłki nie pobieramy natychmiast starszej kopii rekordu
        # z Supabase. Dzięki temu zapisany identyfikator i przycisk PDF są widoczne
        # od razu również wtedy, gdy synchronizacja zdalna potrzebuje chwili.
        just_created = request.args.get("created") == "1"
        if not just_created and not structured:
            maybe_pull_shared_from_supabase(force=True)
        c = conn()
        try:
            cur = c.cursor()
            cur.execute("SELECT * FROM orders WHERE id=? AND order_type='sale'", (order_id,))
            row = cur.fetchone()
            if not row:
                abort(404)
            order = dict(row)
            package_orders = _packed_package_orders(cur, order)
            awaiting_invoice = bool(cur.execute(
                """SELECT 1 FROM packing_batches WHERE root_order_id=? AND invoice_id IS NULL
                   AND (packing_list_id IS NULL OR id IN (SELECT current_batch_id FROM packing_lists)) LIMIT 1""",
                (order_id,),
            ).fetchone())
        finally:
            c.close()

        sample_package = warehouse_sample(order_id,order)
        cfg = inpost_config_summary()
        bundle = request.form.get("bundle") == "1" or request.args.get("bundle") == "1"
        error = norm(request.args.get("inpost_error"))
        recipient_context = None
        recipient_error = ''
        recipient_mode = request.form.get('recipient_mode', 'client')
        recipient_fields = ('name', 'street', 'post_code', 'city', 'phone', 'email')
        recipient_values = {key: norm(request.form.get('recipient_' + key)) for key in recipient_fields}
        if not structured:
            from fulfillment_operations import shipment_recipient_context
            try:
                recipient_context = shipment_recipient_context(order_id)
            except Exception:
                app.logger.exception('INPOST_RECIPIENT_READ order_id=%s', order_id)
                recipient_error = 'Nie można potwierdzić danych odbiorcy. Odśwież formularz przed nadaniem.'
                error = recipient_error
        if request.method == 'POST' and request.form.get('submit_action') == 'prepare_next_shipment':
            import inpost_history, sys
            try:
                backend = sys.modules.get('app') or sys.modules['__main__']
                inpost_history.prepare_current_package(backend, order_id)
                return redirect(url_for('order_inpost_create', order_id=order_id, prepared='1'))
            except (ValueError, InPostError) as exc:
                error = str(exc)
            except Exception:
                app.logger.exception('INPOST_PREPARE_NEXT order_id=%s', order_id)
                error = 'Nie udało się potwierdzić wcześniejszego nadania. Sprawdź wynik przed ponowieniem.'
        structured_package_error = None
        if structured and request.method == "POST" and not norm(order.get("inpost_shipment_id")):
            # The controlled operation ships the actual current parcel. An old
            # invoice for another part of an order neither creates this parcel
            # nor requires a second invoice for it.
            from fulfillment_operations import state as fulfillment_state
            from packing_versions import PackingConflict
            try:
                current = fulfillment_state({'order_id': order_id})['state']
            except PackingConflict as exc:
                return {'ok': False, 'error': str(exc)}
            actual_ids = sorted(int(item['id']) for item in package_orders)
            if (not current['packing_list']['current']
                    or not current['package']['ready_for_shipment']
                    or actual_ids != sorted(current['package']['order_ids'])):
                structured_package_error = 'Nie potwierdzono aktualnej zawartości i zakresu paczki.'
            else:
                c = conn()
                try:
                    linked_invoice = c.execute('''SELECT pb.invoice_id, i.publication_state
                        FROM packing_batches pb LEFT JOIN invoices i ON i.id=pb.invoice_id
                        WHERE pb.id=?''', (current['package']['batch_id'],)).fetchone()
                finally:
                    c.close()
                if (linked_invoice and linked_invoice['invoice_id']
                        and linked_invoice['publication_state'] != 'complete'):
                    structured_package_error = 'Dokończ istniejącą fakturę przypisaną do tej paczki przed nadaniem.'
        if request.method == "POST" and request.form.get('submit_action') != 'prepare_next_shipment':
            if not cfg["configured"]:
                error = "Brak konfiguracji InPost na Renderze: " + ", ".join(cfg["missing"])
            elif norm(order.get("inpost_shipment_id")):
                if structured:
                    return {'ok': True, 'shipment_id': norm(order['inpost_shipment_id']),
                            'tracking': norm(order.get('tracking_no'))}
                enqueue_automatic_inpost_pickup(order["inpost_shipment_id"])
                return redirect(url_for("order_inpost_label", order_id=order_id, bundle="1" if bundle else None))
            elif structured_package_error:
                error = structured_package_error
            elif awaiting_invoice and not structured and not sample_package:
                return redirect(url_for("order_invoice", order_id=order_id, from_packing="1"))
            elif not inpost_label_allowed_for_status(order.get("status")):
                error = "Najpierw wybierz zawartość paczki w kreatorze Pakuj."
            elif recipient_error:
                error = recipient_error
            else:
                address_source = norm(order.get("customer_address"))
                phone = norm(order.get("customer_phone"))
                try:
                    profile = _client_profile_for_email(order.get("customer_email"))
                    address_source = norm(profile.get("address")) or address_source
                    phone = norm(profile.get("phone")) or phone
                except Exception:
                    pass
                from fulfillment_operations import shipping_address_parts
                street, post_code, city = shipping_address_parts(address_source)
                receiver = {
                    "name": order.get("customer_name"), "street": street,
                    "post_code": post_code, "city": city, "phone": phone,
                    "email": order.get("customer_email"),
                }
                if structured and receiver_override is not None:
                    receiver = dict(receiver_override)
                try:
                    recipient_selection = None
                    saved_recipient = (recipient_context or {}).get('saved')
                    if not structured:
                        if saved_recipient:
                            if saved_recipient['state'] != 'SUCCESS':
                                raise InPostError('Wynik wcześniejszego nadania jest niepewny. Odbiorca został zapisany. Sprawdź istniejącą przesyłkę; nie twórz kolejnej.')
                            receiver = dict(saved_recipient['payload']['receiver'])
                            recipient_selection = saved_recipient['payload']['recipient_selection']
                        else:
                            if recipient_mode not in ('client', 'custom'):
                                raise InPostError('Wybierz odbiorcę przesyłki.')
                            if (request.form.get('recipient_mode') is not None
                                    and request.form.get('recipient_fingerprint') != recipient_context['fingerprint']):
                                raise InPostError('Dane klienta lub paczki zmieniły się. Odśwież formularz i sprawdź odbiorcę.')
                            receiver = dict(recipient_context['default'] if recipient_mode == 'client' else recipient_values)
                            labels = dict(name='Nazwa odbiorcy', street='Ulica i numer', post_code='Kod pocztowy',
                                          city='Miejscowość', phone='Telefon', email='E-mail')
                            for key in recipient_fields:
                                receiver[key] = norm(receiver.get(key))
                                if not receiver[key] or len(receiver[key]) > 200:
                                    raise InPostError('Uzupełnij dane odbiorcy: ' + labels[key] + '. W razie potrzeby wybierz innego odbiorcę.')
                            if not re.fullmatch(r'\d{2}-\d{3}', receiver['post_code']):
                                raise InPostError('Kod pocztowy odbiorcy musi mieć format 00-000.')
                            from inpost_module import normalize_polish_phone, split_street_building
                            if len(normalize_polish_phone(receiver['phone'])) != 9:
                                raise InPostError('Podaj 9-cyfrowy telefon odbiorcy (może zawierać +48).')
                            if not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', receiver['email']):
                                raise InPostError('Podaj poprawny e-mail odbiorcy.')
                            split_street_building(receiver['street'], strict=True)
                            recipient_selection = {'mode': recipient_mode, 'scope': recipient_context['scope']}
                    allowed_services = {
                        "inpost_courier_standard", "inpost_courier_express_1700",
                        "inpost_courier_express_1200", "inpost_courier_express_1000",
                    }
                    service = saved_recipient['payload']['service'] if saved_recipient else norm(request.form.get("service"))
                    if service not in allowed_services:
                        raise InPostError("Wybierz poprawny serwis kurierski")
                    parcel = {
                        "length": max(1, round(to_float(request.form.get("length"), 40) * 10, 1)),
                        "width": max(1, round(to_float(request.form.get("width"), 30) * 10, 1)),
                        "height": max(1, round(to_float(request.form.get("height"), 20) * 10, 1)),
                        "weight": max(0.01, to_float(request.form.get("weight"), 5)),
                        "quantity": max(1, min(99, to_int(request.form.get("quantity"), 1))),
                        "non_standard": request.form.get("non_standard") == "1",
                        "comments": norm(request.form.get("comments")),
                    }
                    additional_services = [
                        key for key in ("sms", "email", "rod", "saturday")
                        if request.form.get(key) == "1"
                    ]
                    options = {
                        "additional_services": additional_services,
                        "insurance": max(0, to_float(request.form.get("insurance"), 0)),
                        "cod": max(0, to_float(request.form.get("cod"), 0)),
                    }
                    if saved_recipient:
                        parcel = saved_recipient['payload']['parcel']
                        service = saved_recipient['payload']['service']
                        options = saved_recipient['payload']['options']
                    reference = ", ".join(
                        canonical_order_no(item["id"], item["created_at"], item["order_no"])
                        for item in package_orders
                    )
                    from fulfillment_operations import safe_create_shipment
                    shipment = safe_create_shipment(order_id, receiver, parcel, reference, service, options,
                                                    **({'recipient_selection': recipient_selection} if recipient_selection else {}))
                    shipment_id = norm(shipment.get("id"))
                    tracking_number = norm(shipment.get("tracking_number"))
                    if not shipment_id:
                        raise InPostError("API nie zwróciło identyfikatora przesyłki")
                    # ShipX przygotowuje ofertę i potwierdza przesyłkę
                    # asynchronicznie. Pierwsza odpowiedź często nie ma jeszcze
                    # numeru śledzenia, dlatego przez kilka sekund odpytujemy
                    # utworzony zasób zamiast zostawiać puste pole w zamówieniu.
                    if not tracking_number:
                        for attempt in range(6):
                            if attempt:
                                time.sleep(1)
                            try:
                                current_shipment = inpost_get_shipment(shipment_id)
                            except InPostError:
                                continue
                            tracking_number = norm(current_shipment.get("tracking_number"))
                            if tracking_number:
                                shipment = current_shipment
                                break
                    package_ids = [int(item["id"]) for item in package_orders]
                    persist_inpost_result(package_ids, shipment_id, tracking_number,
                                          enqueue_pickup=not structured,
                                          parcel_count=parcel.get('quantity',1))
                    if structured:
                        return {'ok': True, 'shipment_id': shipment_id, 'tracking': tracking_number}
                    return redirect(url_for(
                        "order_inpost_create", order_id=order_id, created="1",
                        bundle="1" if bundle else None,
                    ))
                except InPostError as exc:
                    error = str(exc)
                except Exception:
                    app.logger.exception('INPOST_CREATE_RESULT order_id=%s', order_id)
                    if structured:
                        raise
                    error = 'Nie potwierdzono wyniku nadania. Sprawdź istniejącą przesyłkę przed ponowieniem.'

        if structured:
            if error:
                return {'ok': False, 'error': error}
            return {'ok': False, 'error': 'Nie potwierdzono utworzenia przesyłki.'}

        # A lost carrier response locks the submitted recipient on this page too.
        if request.method == 'POST' and recipient_context:
            try:
                recipient_context = shipment_recipient_context(order_id)
            except Exception:
                recipient_error = 'Nie można potwierdzić wyniku nadania. Odśwież formularz przed kolejną próbą.'
                error = recipient_error
        saved_recipient = (recipient_context or {}).get('saved')
        recipient_preview = (saved_recipient or {}).get('payload', {}).get('receiver') or (recipient_context or {}).get('default')
        # The confirmed carrier receipt is enough to show/download the existing
        # label even while the order's pointer is missing from the local cache.
        saved_result = saved_inpost_result(saved_recipient, order_id)
        if not norm(order.get('inpost_shipment_id')) and saved_result:
            order = dict(order, inpost_shipment_id=norm(saved_result['id']),
                         tracking_no=norm(saved_result.get('tracking_number')))

        tpl = r"""
        {% extends "base.html" %}{% block content %}
          <div class="card"><div class="flex"><div><h1 style="margin:0 0 8px;">Etykieta InPost</h1><div class="muted">Jedna przesyłka dla zamówień: {{ package_labels|join(', ') }}</div></div><a class="btn right" href="{{ url_for('order_view', order_id=o.id) }}">← Zamówienie</a></div></div>
          <div class="card">
            {% if created and o.inpost_shipment_id %}<div class="hint" style="border-color:#a7e8cf;background:#edfbf6;color:#17684e;margin-bottom:15px;"><b>Przesyłka InPost została utworzona. Stan podjazdu jest pokazany poniżej.</b>{% if o.tracking_no %} Numer: <b>{{ o.tracking_no }}</b>.{% else %} InPost przygotowuje jeszcze numer przesyłki.{% endif %} PDF pobierzesz przyciskiem poniżej.</div>{% endif %}
            {% if pickup %}<div class="hint"><b>{{ pickup.label }}</b>{% if pickup.dispatch_id %} — ID {{ pickup.dispatch_id }}{% endif %}{% if pickup.external_id %}, numer {{ pickup.external_id }}{% endif %}{% if pickup.error %}<p>{{ pickup.error }}</p>{% endif %}<a class="btn" href="{{ url_for('inpost_dispatch_order') }}">Podjazdy i dane odbioru</a></div>{% endif %}
            {% if error %}<div class="hint" style="border-color:#fecaca;background:#fff1f2;margin-bottom:15px;">{{ error }}</div>{% endif %}
            {% if prepared %}<div class="hint">Poprzednie nadania zachowano w historii. Aktualna lista pakowa i faktura pozostają bez zmian. Możesz teraz nadać tę paczkę.</div>{% endif %}
            {% if previous_shipments %}<div class="hint"><b>Część zamówień ma wcześniejsze nadanie.</b> Jeśli pakujesz kolejną dostawę, potwierdź zakończenie poprzedniego etapu. Aplikacja sprawdzi odbiór przez InPost i zachowa stare etykiety w historii. Lista pakowa nie zostanie wysłana ponownie.<form method="post"><button class="btn" name="submit_action" value="prepare_next_shipment" type="submit">Przygotuj kolejne nadanie dla tej listy</button></form></div>{% endif %}
            {% if not cfg.configured %}<div class="hint">Dodaj na Renderze zmienną <b>INPOST_API_TOKEN</b>. ID organizacji aplikacja pobierze automatycznie.</div>{% endif %}
            {% if saved_recipient and recipient_preview %}
              <div class="hint"><b>Odbiorca zapisany dla przesyłki</b><p>{{ recipient_preview.name }}<br>{{ recipient_preview.street }}<br>{{ recipient_preview.post_code }} {{ recipient_preview.city }}<br>{{ recipient_preview.phone }} · {{ recipient_preview.email }}</p>
              {% if saved_recipient and saved_recipient.state != 'SUCCESS' %}<p>Trwa wyjaśnianie wyniku nadania. Dane odbiorcy są zablokowane, aby nie utworzyć drugiej przesyłki.</p>{% endif %}</div>
            {% endif %}
            {% if o.inpost_shipment_id %}<div class="flex"><span class="badge">Przesyłka już utworzona</span><a class="btn primary" href="{{ url_for('order_inpost_label', order_id=o.id, bundle='1' if bundle else None) }}">Pokaż etykietę</a><a class="btn" href="{{ url_for('order_view', order_id=o.id) }}">Wróć do zamówienia</a></div>{% else %}
            <form method="post" class="row">
              {% if bundle %}<input type="hidden" name="bundle" value="1">{% endif %}
              {% if not saved_recipient %}
              <section style="grid-column:1/-1">
                <h2>Odbiorca przesyłki</h2>
                <p class="muted small">Jeden odbiorca dla całej paczki. Wybór dotyczy tego nadania i nie zmienia danych klienta ani faktury.</p>
                <input type="hidden" name="recipient_fingerprint" value="{{ recipient_context.fingerprint if recipient_context else '' }}">
                <label for="recipient-mode">Adres dostawy</label>
                <select id="recipient-mode" name="recipient_mode"><option value="client" {% if recipient_mode == 'client' %}selected{% endif %}>Adres wysyłki klienta</option><option value="custom" {% if recipient_mode == 'custom' %}selected{% endif %}>Inny odbiorca — dropshipping</option></select>
                <div id="recipient-client" class="hint" {% if recipient_mode == 'custom' %}hidden{% endif %}>
                  {% if recipient_context %}{% set r = recipient_context.default %}<b>{{ r.name }}</b><br>{{ r.street }}<br>{{ r.post_code }} {{ r.city }}<br>{{ r.phone }} · {{ r.email }}{% endif %}
                </div>
                <fieldset id="recipient-custom" style="border:0;padding:16px 0 0;margin:0" {% if recipient_mode != 'custom' %}hidden disabled{% endif %}>
                  <div class="row">
                    {% for key, label in [('name','Imię i nazwisko lub nazwa firmy'),('street','Ulica i numer budynku/lokalu'),('post_code','Kod pocztowy'),('city','Miejscowość'),('phone','Telefon odbiorcy'),('email','E-mail odbiorcy')] %}
                    <div><label for="recipient-{{ key }}">{{ label }}</label><input id="recipient-{{ key }}" name="recipient_{{ key }}" type="{{ 'email' if key == 'email' else 'tel' if key == 'phone' else 'text' }}" value="{{ recipient_values[key] }}" maxlength="200" required {% if key == 'post_code' %}placeholder="00-000" pattern="[0-9]{2}-[0-9]{3}"{% endif %}></div>
                    {% endfor %}
                  </div>
                  <p class="muted small">Dostawa na terenie Polski. Telefon i e-mail służą do obsługi przesyłki i powiadomień InPost. Faktura trafia do dotychczasowego klienta.</p>
                </fieldset>
              </section>
              <script>
                (() => { const mode = document.getElementById('recipient-mode');
                  const update = () => { const custom = mode.value === 'custom';
                    document.getElementById('recipient-client').hidden = custom;
                    const fields = document.getElementById('recipient-custom'); fields.hidden = !custom; fields.disabled = !custom;
                  }; mode.addEventListener('change', update); update(); })();
              </script>
              {% endif %}
              <fieldset class="row" style="grid-column:1/-1;border:0;padding:0;margin:0" {% if saved_recipient %}disabled{% endif %}>
              <div><label class="muted small">Serwis</label><select name="service" required><option value="inpost_courier_standard" {% if request.form.get('service', 'inpost_courier_standard') == 'inpost_courier_standard' %}selected{% endif %}>Kurier Standard</option><option value="inpost_courier_express_1700" {% if request.form.get('service', 'inpost_courier_standard') == 'inpost_courier_express_1700' %}selected{% endif %}>Doręczenie 17:00</option><option value="inpost_courier_express_1200" {% if request.form.get('service', 'inpost_courier_standard') == 'inpost_courier_express_1200' %}selected{% endif %}>Doręczenie 12:00</option><option value="inpost_courier_express_1000" {% if request.form.get('service', 'inpost_courier_standard') == 'inpost_courier_express_1000' %}selected{% endif %}>Doręczenie 10:00</option></select></div>
              <div><label class="muted small">Liczba paczek</label><input type="number" name="quantity" value="{{ request.form.get('quantity', '1') }}" min="1" max="99" required></div>
              <div><label class="muted small">Długość (cm)</label><input type="number" name="length" value="{{ request.form.get('length', '40') }}" min="0.1" max="350" step="0.1" required></div>
              <div><label class="muted small">Szerokość (cm)</label><input type="number" name="width" value="{{ request.form.get('width', '30') }}" min="0.1" max="240" step="0.1" required></div>
              <div><label class="muted small">Wysokość (cm)</label><input type="number" name="height" value="{{ request.form.get('height', '20') }}" min="0.1" max="240" step="0.1" required></div>
              <div><label class="muted small">Waga (kg)</label><input type="number" name="weight" value="{{ request.form.get('weight', '5') }}" min="0.01" max="50" step="0.01" required></div>
              <div><label class="muted small">Rodzaj</label><select name="non_standard"><option value="0">Standardowa</option><option value="1" {% if request.form.get('non_standard') == '1' %}selected{% endif %}>Niestandardowa</option></select></div>
              <div><label class="muted small">Dodatkowa ochrona (PLN)</label><input type="number" name="insurance" value="{{ request.form.get('insurance', '0') }}" min="0" step="0.01"></div>
              <div><label class="muted small">Pobranie COD (PLN)</label><input type="number" name="cod" value="{{ request.form.get('cod', '0') }}" min="0" step="0.01"><div class="muted small">Ochrona musi być ≥ pobraniu.</div></div>
              <div><label class="muted small">Uwagi dla InPost</label><input name="comments" maxlength="100" value="{{ request.form.get('comments', '') }}"></div>
              <div style="grid-column:1/-1" class="flex"><label><input type="checkbox" name="sms" value="1" {% if request.form.get('sms') == '1' %}checked{% endif %}> Serwis SMS</label><label><input type="checkbox" name="email" value="1" {% if request.form.get('email') == '1' %}checked{% endif %}> Serwis Email</label><label><input type="checkbox" name="rod" value="1" {% if request.form.get('rod') == '1' %}checked{% endif %}> Zwrot dokumentów</label><label><input type="checkbox" name="saturday" value="1" {% if request.form.get('saturday') == '1' %}checked{% endif %}> Doręczenie w sobotę</label></div>
              </fieldset>
              <div style="grid-column:1/-1"><button class="btn primary" type="submit" {% if recipient_error or (saved_recipient and saved_recipient.state != 'SUCCESS') %}disabled{% endif %} {% if not saved_recipient %}onclick="return confirm('Nadać przesyłkę do wskazanego odbiorcy i dodać ją do najbliższego podjazdu?')"{% endif %}>{{ 'Sprawdź przesyłkę' if saved_recipient else 'Nadaj przesyłkę' }}</button></div>
            </form>{% endif %}
          </div>
        {% endblock %}
        """
        labels = [canonical_order_no(item["id"], item["created_at"], item["order_no"]) for item in package_orders]
        return render_template_string(tpl, title="Etykieta InPost", base_url=BASE_URL, db_path=DB_PATH, o=order, cfg=cfg, error=error, package_labels=labels, bundle=bundle, created=just_created, pickup=inpost_pickup_status(order.get("inpost_shipment_id")), previous_shipments=any(norm(item.get('inpost_shipment_id')) and norm(item.get('inpost_shipment_id')) != norm(saved_result.get('id')) for item in package_orders), prepared=request.args.get('prepared') == '1', recipient_context=recipient_context, recipient_mode=recipient_mode, recipient_values=recipient_values, recipient_preview=recipient_preview, saved_recipient=saved_recipient, recipient_error=recipient_error)


    @app.route("/orders/<int:order_id>/inpost", methods=["GET", "POST"])
    def order_inpost_create(order_id):
        from fulfillment_operations import ui_write
        if request.method == 'POST':
            with ui_write(order_id):
                return order_inpost_create_service(order_id, request=request, session=session)
        return order_inpost_create_service(order_id, request=request, session=session)




    @app.get("/orders/<int:order_id>/inpost/label")
    def order_inpost_label(order_id):
        maybe_pull_shared_from_supabase(force=True)
        c = conn()
        try:
            row = c.execute("SELECT * FROM orders WHERE id=? AND order_type='sale'", (order_id,)).fetchone()
        finally:
            c.close()
        if not row:
            abort(404)
        shipment_id = norm(row["inpost_shipment_id"])
        if not shipment_id:
            from fulfillment_operations import shipment_recipient_context
            try:
                saved = shipment_recipient_context(order_id).get('saved')
                result = saved_inpost_result(saved, order_id)
            except Exception:
                app.logger.exception('INPOST_LABEL_RECEIPT_READ order_id=%s', order_id)
                result = {}
            if not result:
                return redirect(url_for("order_inpost_create", order_id=order_id))
            shipment_id = norm(result['id'])
            row = dict(row, inpost_shipment_id=shipment_id,
                       tracking_no=norm(result.get('tracking_number')))
        # Przy okazji pobrania uzupełnij numer, jeśli pierwsza odpowiedź ShipX
        # podczas tworzenia przesyłki jeszcze go nie zawierała.
        if not norm(row["tracking_no"]):
            try:
                current_shipment = inpost_get_shipment(shipment_id)
                refreshed_tracking = norm(current_shipment.get("tracking_number"))
                if refreshed_tracking:
                    c = conn()
                    try:
                        c.execute("UPDATE orders SET tracking_no=?, carrier='inpost' WHERE inpost_shipment_id=?", (refreshed_tracking, shipment_id))
                        c.commit()
                        changed_ids = [int(item["id"]) for item in c.execute("SELECT id FROM orders WHERE inpost_shipment_id=?", (shipment_id,)).fetchall()]
                    finally:
                        c.close()
                    if supabase_enabled() and changed_ids:
                        try:
                            sync_local_rows_to_supabase("orders", "id", changed_ids)
                        except Exception as exc:
                            app.logger.warning("Nie udało się zsynchronizować numeru InPost: %s", exc)
            except InPostError:
                pass
        label_error = None
        pdf = None
        for attempt in range(3):
            try:
                pdf = inpost_get_label(shipment_id, "pdf", "A6")
                break
            except InPostError as exc:
                label_error = exc
                if attempt < 2:
                    time.sleep(1)
        if pdf is None:
            return redirect(url_for(
                "order_inpost_create", order_id=order_id,
                inpost_error=(str(label_error)[:240] if label_error else "Etykieta nie jest jeszcze gotowa. Spróbuj ponownie."),
                bundle="1" if request.args.get("bundle") == "1" else None,
            ))
        filename_root = safe_filename(canonical_order_no(row["id"], row["created_at"], row["order_no"]))
        if request.args.get("bundle") == "1":
            pack_path = norm(session.get(f"inpost_pack_path_{order_id}"))
            if pack_path and os.path.isfile(pack_path):
                try:
                    writer = PdfWriter()
                    writer.append(pack_path)
                    writer.append(io.BytesIO(pdf))
                    combined = io.BytesIO()
                    writer.write(combined)
                    writer.close()
                    combined.seek(0)
                    return send_file(
                        combined, mimetype="application/pdf", as_attachment=True,
                        download_name=filename_root + "_pakiet_A4_lista_A6_InPost.pdf", max_age=0,
                    )
                except Exception as exc:
                    app.logger.exception("Nie udało się połączyć listy A4 z etykietą A6: %s", exc)
        filename = filename_root + "_InPost_A6.pdf"
        return send_file(io.BytesIO(pdf), mimetype="application/pdf", as_attachment=True, download_name=filename, max_age=0)




    @app.route("/inpost/dispatch", methods=["GET", "POST"])
    def inpost_dispatch_order():
        import inpost_pickups, sys
        backend=sys.modules["app"] if "app" in sys.modules else sys.modules["__main__"]
        store=inpost_pickups.Store(backend)
        pickup=inpost_pickups.company_pickup(backend)
        now=inpost_pickups._local_now()
        cutoff=inpost_pickups.cutoff_time()
        def can_create(job):
            day=inpost_pickups._job_date(job)
            return (now.weekday()<5 and (not day or day==now.date().isoformat())
                    and now.time()<=cutoff.replace(second=59,microsecond=999999))
        message=""
        if request.method=="POST":
            sid=norm(request.form.get("shipment_id"))
            current=next(iter(store.rows(sid)),None) if sid else None
            if not current:
                return "Nie znaleziono przesyłki w kolejce podjazdów. Odśwież widok.",404
            corrected=request.form.get("action")=="correct"
            if corrected:
                supplied={key:norm(request.form.get(key)) for key in pickup}
                try:
                    if not store.correct_address(sid,supplied):
                        return "Nie można zmienić danych już wysłanego lub nierozstrzygniętego zlecenia.",409
                except ValueError as exc:
                    return str(exc),400
            current=next(iter(store.rows(sid)),None)
            if not current:
                return "Przesyłka zmieniła się. Odśwież widok podjazdów.",409
            day=inpost_pickups._job_date(current)
            group=[row for row in store.rows() if inpost_pickups._job_date(row)==day] if day else [current]
            reconcile=any(int(row.get('attempted') or 0) or row.get('dispatch_id') for row in group)
            allow_create=can_create(current)
            if allow_create or reconcile:
                result=inpost_pickups.process_one(backend,sid,allow_create=allow_create)
                message=(result or {}).get('message') or "Sprawdzono wcześniejsze zlecenie. Aktualny wynik jest pokazany przy przesyłce."
            else:
                prefix="Dane odbioru zapisane. " if corrected else ""
                if day and day>now.date().isoformat():
                    message=prefix+f"Podjazd jest zaplanowany na {day}. Nie zamówiono kuriera wcześniej."
                else:
                    message=prefix+f"Nowy podjazd można zamówić w zaplanowanym dniu roboczym do {cutoff:%H:%M}. Nie wysłano zlecenia do InPost."
        jobs=store.rows()
        for job in jobs:
            job["label"]=inpost_pickups.LABELS.get(job["state"],job["state"])
            job["pickup"]=json.loads(job["pickup_json"])
            job["can_create"]=can_create(job)
        return render_template_string("""{% extends 'base.html' %}{% block content %}
          <div class="card"><h1>Podjazdy kuriera InPost</h1>
          <p>Paczki są łączone w dzienny podjazd. Nowe zlecenie można wysłać do {{ cutoff }} w zaplanowanym dniu odbioru.
          Utworzenie etykiety ani zlecenia podjazdu nie oznacza fizycznego wydania towaru.</p>
          <a class="btn" href="{{ url_for('orders') }}">Zamówienia</a>{% if message %}<p>{{ message }}</p>{% endif %}</div>
          {% for job in jobs %}<div class="card"><h2>Przesyłka {{ job.shipment_id }}</h2>
          <p><b>{{ job.label }}</b>{% if job.dispatch_id %} — ID {{ job.dispatch_id }}{% endif %}{% if job.external_id %}, numer {{ job.external_id }}{% endif %}</p>
          <p>Odbiór: {{ job.pickup.name }}, {{ job.pickup.street }}, {{ job.pickup.post_code }} {{ job.pickup.city }}, tel. {{ job.pickup.phone }}</p>
          {% if job.error %}<p class="hint">{{ job.error }}</p>{% endif %}
          {% if not job.attempted and job.state in ['configuration_error','pending'] %}
          <form method="post"><input type="hidden" name="shipment_id" value="{{ job.shipment_id }}"><input type="hidden" name="action" value="correct">
          {% for key,label in [('name','Nazwa'),('street','Ulica i numer'),('post_code','Kod pocztowy'),('city','Miasto'),('phone','Telefon'),('email','E-mail'),('comment','Uwagi')] %}
          <label>{{ label }}<input name="{{ key }}" value="{{ job.pickup.get(key,'') }}" {% if key not in ['email','comment'] %}required{% endif %}></label>{% endfor %}
          <button class="btn" type="submit">{{ 'Zapisz dane i zamów kuriera' if job.can_create else 'Zapisz dane odbioru' }}</button></form>
          {% elif job.state not in ['rejected','collected'] %}<form method="post"><input type="hidden" name="shipment_id" value="{{ job.shipment_id }}"><button class="btn" type="submit">Sprawdź wcześniejsze zlecenie</button></form>{% endif %}
          </div>{% endfor %}{% if not jobs %}<div class="card">Brak przesyłek w kolejce automatycznych podjazdów.</div>{% endif %}
        {% endblock %}""",title="Podjazdy InPost",jobs=jobs,message=message,cutoff=cutoff.strftime('%H:%M'))


    @app.post("/orders/<int:order_id>/shipped")
    def order_mark_shipped(order_id):
        import packing_versions
        from contextlib import ExitStack
        from fulfillment_operations import ui_write
        c = conn()
        try:
            package = packing_versions.current_for_order(c, order_id)
            root = c.execute('SELECT root_order_id FROM packing_batches WHERE id=?',
                (package['batch_id'],)).fetchone() if package else None
            locked_ids = set(package['order_ids'] if package else [order_id])
            if root:
                locked_ids.add(int(root[0]))
        finally:
            c.close()
        with ExitStack() as locks:
            for oid in sorted(locked_ids):
                locks.enter_context(ui_write(oid))
            return order_mark_shipped_service(order_id, locked_ids=locked_ids)


    def order_mark_shipped_service(order_id, locked_ids=None):
        import packing_versions, shipment_amendments, shipment_rebind, shipment_join, sys
        tracking_no = re.sub(r"\s+", "", norm(request.form.get("tracking_no")))
        carrier = norm(request.form.get("carrier")).lower()
        notify_customer = request.form.get("notify_customer") == "1"
        if not tracking_no or len(tracking_no) > 120:
            return "Podaj poprawny numer przesyłki", 400

        if carrier not in {"inpost", "dpd", "fedex", "dhl", "ups"}:
            return "Wybierz poprawnego kuriera", 400

        maybe_pull_shared_from_supabase(force=True)
        backend = sys.modules.get('app') or sys.modules['__main__']
        try:
            durable = shipment_join.durable_matches(backend, carrier, tracking_no)
            packing_versions.prepare_write_evidence(backend, sorted({order_id, *durable}))
        except Exception:
            app.logger.exception('MANUAL_SHIPMENT_RECONCILIATION order_id=%s', order_id)
            return 'Nie potwierdzono zapisu bieżącej listy. Nie zmieniono przesyłki; ponów po sprawdzeniu połączenia.', 503
        c = conn()
        try:
            cur = c.cursor()
            cur.execute("SELECT * FROM orders WHERE id=? AND order_type='sale'", (order_id,))
            row = cur.fetchone()
            if not row:
                abort(404)
            order = dict(row)
            backend = sys.modules.get('app') or sys.modules['__main__']
            c.execute('BEGIN IMMEDIATE')
            version_before = packing_versions.current_for_order(c, order_id)
            if locked_ids is not None and version_before and not set(version_before['order_ids']).issubset(locked_ids):
                raise packing_versions.PackingConflict('Zakres paczki zmienił się. Odśwież zamówienie przed zapisaniem numeru.')
            expected = packing_versions.shipment_form_version(c, version_before)
            # A manually entered number identifies THIS shipment. A stale
            # InPost ID on an older partial order must not select the old parcel.
            shipment_key = carrier + ':' + tracking_no
            matches = [dict(r) for r in c.execute('SELECT * FROM packing_shipments WHERE shipment_key=? OR (carrier=? AND tracking=?)',
                              (shipment_key, carrier, tracking_no))]
            shipment_join.verify_restored(matches, durable)
            matches = shipment_amendments.effective_shipments(c, matches)
            same_list = [r for r in matches if version_before and int(r['final_batch_id']) == int(version_before['batch_id'])]
            prior = same_list[0] if same_list else (matches[0] if matches else None)
            amended = False
            amended_sid = ''
            # A repeated completed correction may carry the original form token.
            # It can only revisit the same final list, never bind a different one.
            completed_amendment = bool((shipment_rebind.is_replay(c, prior, request.form.get('shipment_form_version'))
                or shipment_join.replay(c, prior, request.form.get('shipment_form_version'))) and version_before
                and int(version_before['batch_id']) == int(prior['final_batch_id']))
            if not expected or (request.form.get('shipment_form_version') != expected and not completed_amendment):
                raise packing_versions.PackingConflict('Lista lub numer przesyłki zmieniły się. Odśwież zamówienie i wpisz numer dla aktualnej paczki.')
            if prior:
                if version_before and int(version_before['batch_id']) != int(prior['final_batch_id']):
                    old_invoice = c.execute('SELECT invoice_id FROM packing_batches WHERE id=?',
                                            (prior['final_batch_id'],)).fetchone()
                    separate_invoice = bool(old_invoice and old_invoice[0] != version_before.get('invoice_id')
                        and c.execute('SELECT 1 FROM invoices WHERE id=?', (old_invoice[0],)).fetchone())
                    if separate_invoice or len(matches) > 1:
                        summary = shipment_join.validate(c, matches, version_before)
                        if request.form.get('join_existing') != summary['token']:
                            c.rollback()
                            return render_template('shipment_join.html', summary=summary, carrier=carrier,
                                tracking=tracking_no, order_id=order_id, form_version=expected,
                                title='Dołącz listę do paczki', base_url=BASE_URL, db_path=DB_PATH), 409
                        shipment_key = shipment_join.key(version_before, carrier, tracking_no)
                        shipment_join.record(c, version_before, shipment_key, matches, expected,
                                             session.get('internal_actor_id') or 'admin')
                        prior = None
                        notify_customer = False
                    else:
                        amended_sid = shipment_rebind.validate(c, prior, version_before)
                        correction = shipment_amendments.amend(c, prior, version_before,
                            actor=session.get('internal_actor_id') or 'admin',
                            reason='Numer przesyłki przypisany z aktualnej listy po regeneracji faktury.',
                            request_version=expected)
                        prior = dict(c.execute('SELECT * FROM packing_shipments WHERE shipment_key=?',
                                               (correction['final_key'],)).fetchone())
                        amended = True
                elif prior['shipment_key'].startswith('amend:'):
                    amended = True
                    amended_sid = shipment_rebind.validate(c, prior, version_before)
                if prior:
                    shipment_key = prior['shipment_key']
                    if shipment_key.startswith('join:'):
                        notify_customer = False
            packing = (packing_versions.batch_result(c, prior['final_batch_id'], mode='final') if prior else
                       packing_versions.ensure_current_for_shipment(backend, c, order_id))
            package_order_ids = packing['order_ids']
            if order_id not in package_order_ids:
                raise packing_versions.PackingConflict('Numer przesyłki jest przypisany do innego zakresu zamówień.')
            package_orders = [dict(r) for r in c.execute(
                'SELECT * FROM orders WHERE id IN (' + ','.join('?' for _ in package_order_ids) + ') ORDER BY id',
                package_order_ids)]
            shipping_before = {r['id']: dict(r) for r in package_orders}
            with open(packing['document_path'], 'rb') as packing_file:
                packing_attachment = {'filename': 'lista_pakowa.pdf', 'content': packing_file.read()}
            placeholders = ",".join(["?"] * len(package_order_ids))
            existing_join = prior and prior['shipment_key'].startswith('join:')
            shipped_at = prior['confirmed_at'] if amended or existing_join else now_iso()
            if amended:
                # Metadata reconciliation does not notify the customer again.
                notify_customer = False
            packing_versions.confirm_shipment(c, batch_id=packing['batch_id'],
                shipment_key=shipment_key, confirmed_at=shipped_at,
                carrier=carrier, tracking=tracking_no, order_ids=package_order_ids)
            previous_shipping_ids = {}
            for member in package_orders:
                old_id = str(member.get('inpost_shipment_id') or '')
                if not amended and old_id and (carrier != 'inpost' or norm(member.get('tracking_no')) != tracking_no):
                    # Keep a durable audit of the replaced pointer. This is NOT
                    # provider collection evidence and does not release API claims.
                    previous_shipping_ids[member['id']] = old_id
                    proof = {'previous': {key: member.get(key) for key in
                        ('inpost_shipment_id','tracking_no','carrier','shipped_at','inpost_label_format')},
                        'shipment_key': shipment_key, 'batch_id': packing['batch_id'], 'recorded_at': shipped_at}
                    c.execute('INSERT OR IGNORE INTO fulfillment_verifications VALUES(?,?,?)',
                        (member['id'], 'external_shipment:' + shipment_key, json.dumps(proof)))
                    c.execute("UPDATE orders SET inpost_shipment_id='',inpost_label_format='' WHERE id=? AND inpost_shipment_id=?",
                              (member['id'], old_id))
            if amended_sid:
                c.execute('UPDATE orders SET inpost_shipment_id=?,inpost_label_format=\'pdf\' WHERE id IN ('
                          + ','.join('?' for _ in package_order_ids) + ')', (amended_sid, *package_order_ids))
            # Invoicing or the previous status cannot prove physical shipment.
            # Count only confirmed parcel snapshots, resolving corrections once.
            shipment_rows = list(c.execute(
                f"""SELECT DISTINCT ps.* FROM packing_shipments ps
                    JOIN packing_allocations pa ON pa.batch_id=ps.final_batch_id
                    WHERE pa.order_id IN ({placeholders})""", package_order_ids))
            finals = shipment_amendments.effective_shipments(c, shipment_rows)
            shipped_units = {}
            for batch_id in {int(row['final_batch_id']) for row in finals}:
                for allocation in c.execute('SELECT order_item_id,qty FROM packing_allocations WHERE batch_id=?', (batch_id,)):
                    iid = int(allocation['order_item_id'])
                    shipped_units[iid] = shipped_units.get(iid, 0) + int(allocation['qty'])
            for member in package_orders:
                required = list(c.execute('SELECT id,qty FROM order_items WHERE order_id=? AND qty>0', (member['id'],)))
                complete = bool(required) and all(shipped_units.get(int(row['id']), 0) >= int(row['qty']) for row in required)
                status = norm(member.get('status')).lower()
                if status not in {'issued', 'completed'}:
                    status = 'shipped' if complete else 'partially_shipped'
                cur.execute('UPDATE orders SET status=?,tracking_no=?,carrier=?,shipped_at=? WHERE id=?',
                            (status, tracking_no, carrier, shipped_at, member['id']))
            cur.execute(f"SELECT * FROM orders WHERE id IN ({placeholders}) ORDER BY id", tuple(package_order_ids))
            package_orders = [dict(item) for item in cur.fetchall()]
            if amended_sid:
                inpost_tracking.reconcile_amendment_notification(c, amended_sid, packing['batch_id'], package_orders)
            packing_versions.stage_evidence(backend, c, package_order_ids,
                allow_replace=not version_before and not prior)
            c.commit()
            order = next((item for item in package_orders if to_int(item.get("id"), 0) == order_id), package_orders[0])
        except (packing_versions.PackingConflict, OSError) as exc:
            c.rollback()
            return str(exc), 409
        finally:
            c.close()

        if supabase_enabled():
            try:
                # Nie wysyłamy całego rekordu. Jedna brakująca w chmurze kolumna
                packing_versions.sync_evidence(backend, package_order_ids)
                # opcjonalnego modułu mogłaby odrzucić PATCH i po kolejnym pullu
                # cofnąć status oraz tracking do wartości sprzed wysyłki.
                for package_order in package_orders:
                    pointer_clear = ({'inpost_shipment_id': '', 'inpost_label_format': ''}
                                     if package_order['id'] in previous_shipping_ids else {})
                    if amended_sid:
                        pointer_clear = {'inpost_shipment_id': amended_sid, 'inpost_label_format': 'pdf'}
                    pointer_filter = ({'inpost_shipment_id': [previous_shipping_ids[package_order['id']], '']}
                                      if package_order['id'] in previous_shipping_ids else {})
                    if amended:
                        before = shipping_before[package_order['id']]
                        pointer_filter = {
                            'inpost_shipment_id': list(dict.fromkeys([before.get('inpost_shipment_id'), amended_sid])),
                            'tracking_no': list(dict.fromkeys([before.get('tracking_no'), tracking_no])),
                            'carrier': list(dict.fromkeys([before.get('carrier'), carrier])),
                            'status': list(dict.fromkeys([before.get('status'), package_order.get('status')])),
                            'warehouse_issued': before.get('warehouse_issued'),
                        }
                    supabase_update_rows(
                        "orders",
                        {
                            "status": package_order.get("status"),
                            "tracking_no": tracking_no,
                            "carrier": carrier,
                            "shipped_at": shipped_at,
                            "warehouse_issued": int(package_order.get("warehouse_issued") or 0),
                            **pointer_clear,
                        },
                        {"id": int(package_order["id"]), **pointer_filter},
                    )
            except Exception as exc:
                app.logger.exception("Nie udało się zsynchronizować wysyłki zamówienia %s: %s", order_id, exc)
                return redirect(url_for(
                    "order_view", order_id=order_id,
                    shipment_email_error="Nie zapisano statusu wysyłki w chmurze. E-mail nie został ponownie wysłany. Spróbuj ponownie po sprawdzeniu połączenia.",
                ))

        if not notify_customer:
            return redirect(url_for('order_view', order_id=order_id, shipment_sent='1', notification_skipped='1',
                                    **({'shipment_rebound': '1'} if amended else {})))
        try:
            result = _send_orders_shipped_email(package_orders, tracking_no, carrier, packing_attachment)
        except Exception as exc:
            result = {"ok": False, "error": str(exc)}
        tracking_hash = hashlib.sha256(tracking_no.encode("utf-8")).hexdigest()[:16]
        for package_order in package_orders:
            package_order_id = to_int(package_order.get("id"), 0)
            event_key = f"order_shipped:{package_order_id}:{carrier}:{tracking_hash}"
            _record_email_event(event_key, "order_shipped", package_order_id, package_order.get("customer_email"), result)
        if result.get("ok"):
            return redirect(url_for("order_view", order_id=order_id, shipment_sent="1"))
        return redirect(url_for(
            "order_view",
            order_id=order_id,
            shipment_email_error=norm(result.get("error"))[:240] or "nieznany błąd",
        ))




    def order_packing_list_download_admin_service(
        order_id, *, request, session=None, structured=False, defer_persistence=False,
        selected_order_ids=None
    ):
        """Generuje wspolna liste pakowania dla zamowien tego samego klienta."""
        selected_carrier = norm(request.form.get("carrier") or request.args.get("carrier")).lower()
        after_invoice = request.args.get("after_invoice") == "1"
        if after_invoice:
            tpl = r"""
            {% extends "base.html" %}{% block content %}
              <style>
                .carrier-options{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:18px}
                .carrier-option{display:flex;flex-direction:column;min-height:190px;text-decoration:none;color:inherit;overflow:hidden;transition:transform .16s ease,border-color .16s ease,box-shadow .16s ease}
                .carrier-option:hover{transform:translateY(-2px);border-color:#bdcaf5;box-shadow:0 18px 42px rgba(31,55,105,.13)}
                .carrier-option-head{display:flex;align-items:center;gap:14px;margin-bottom:14px}
                .carrier-icon{display:grid;place-items:center;flex:0 0 48px;width:48px;height:48px;border-radius:15px;background:#edf3ff;color:#4166d3;font-size:22px;font-weight:900}
                .carrier-option.other .carrier-icon{background:#f2f4f8;color:#65728a}
                .carrier-option h2{margin:0;font-size:20px}
                .carrier-option p{margin:0;line-height:1.6;max-width:520px}
                .carrier-action{margin-top:auto;padding-top:24px}.carrier-action .btn{pointer-events:none}
                @media(max-width:760px){.carrier-options{grid-template-columns:1fr}.carrier-option{min-height:170px}}
              </style>
              <div class="card">
                <div class="flex">
                  <div><h1 style="margin:0 0 8px;">Wybierz kuriera</h1><div class="muted">Faktura jest już wystawiona. Wybierz sposób nadania paczki.</div></div>
                  <a class="btn right" href="{{ url_for('order_view', order_id=order_id) }}">← Zamówienie</a>
                </div>
              </div>
              <div class="carrier-options">
                <a class="card carrier-option" href="{{ url_for('order_inpost_create', order_id=order_id, bundle='1') }}">
                  <div class="carrier-option-head"><span class="carrier-icon">I</span><h2>InPost</h2></div>
                  <p class="muted">Uzupełnij dane paczki, utwórz etykietę A6 i zamów podjazd kuriera.</p>
                  <div class="carrier-action"><span class="btn primary">Wybierz InPost →</span></div>
                </a>
                <a class="card carrier-option other" href="{{ url_for('order_view', order_id=order_id, manual_shipment='1') }}#manual-shipment">
                  <div class="carrier-option-head"><span class="carrier-icon">↗</span><h2>Przesyłka już nadana</h2></div>
                  <p class="muted">Wpisz numer przesyłki nadanej poza aplikacją — także InPost. Nie zamówisz kolejnego kuriera.</p>
                  <div class="carrier-action"><span class="btn">Podłącz numer przesyłki →</span></div>
                </a>
              </div>
            {% endblock %}
            """
            return render_template_string(tpl, title="Wybierz kuriera", base_url=BASE_URL, db_path=DB_PATH, order_id=order_id)
        if selected_carrier not in {"inpost", "other", "pending"}:
            selected_carrier = "pending"
        if not structured:
            maybe_pull_shared_from_supabase()
        c = conn()
        cur = c.cursor()
        cur.execute("SELECT * FROM orders WHERE id=? AND order_type='sale'", (order_id,))
        order_row = cur.fetchone()
        if not order_row:
            c.close()
            return "Nie znaleziono zamowienia", 404
        held = display_reserved_quantities(cur)
        sample_package = warehouse_sample(order_id,dict(order_row))
        if sample_package:
            selected_order_ids = [order_id]
        import packing_versions
        logical = packing_versions.resolve_list(c, order_id)
        expected_current = int(logical['current_batch_id']) if logical else 0
        import packing_correction
        packing_form_version = packing_correction.form_version(c, order_id)
        candidate_orders = [dict(order_row)]
        recipient = _email_key(order_row["customer_email"])
        if recipient and not sample_package:
            # Jedno klikniecie „Pakuj” obejmuje pozostale potwierdzone zamowienia
            # tego samego klienta. Dzieki temu powstaje jeden dokument i jeden
            # zbiorczy e-mail, zamiast osobnej wiadomosci dla kazdego zamowienia.
            cur.execute("""
              SELECT *
              FROM orders
              WHERE id<>?
                AND LOWER(TRIM(COALESCE(customer_email,'')))=?
                AND LOWER(COALESCE(status,'')) IN ('confirmed','packed','packed_partial','partially_shipped')
                AND order_type='sale' AND COALESCE(idempotency_key,'') NOT LIKE 'architect-sample:%'
              ORDER BY created_at, id
            """, (order_id, recipient))
            candidate_orders.extend(dict(row) for row in cur.fetchall())

        candidate_by_id = {int(order["id"]): order for order in candidate_orders}
        if selected_order_ids is not None:
            selected_ids = {int(value) for value in selected_order_ids}
            if not selected_ids or int(order_id) not in selected_ids or not selected_ids.issubset(candidate_by_id):
                c.close()
                return 'Zakres pakowania nie należy do wskazanego klienta lub zamówienia.', 409
            candidate_by_id = {key: value for key, value in candidate_by_id.items() if key in selected_ids}
        candidate_ids = sorted(candidate_by_id)
        placeholders = ",".join(["?"] * len(candidate_ids))
        cur.execute(f"""
          SELECT oi.id, oi.order_id, oi.product_id, oi.qty, p.sku, p.model, p.name,
                 COALESCE(s.qty,0) AS stock_qty
          FROM order_items oi
          JOIN products p ON p.id=oi.product_id
          LEFT JOIN stock s ON s.product_id=oi.product_id
          WHERE oi.order_id IN ({placeholders})
          ORDER BY oi.order_id, oi.id
        """, tuple(candidate_ids))
        order_items = [dict(row) for row in cur.fetchall()]
        c.close()
        if not order_items:
            return "Brak pozycji zamowienia", 400
        if sample_package:
            from architect_sample_shipping import validate_sample_items
            from types import SimpleNamespace
            validate_sample_items(SimpleNamespace(supabase_request=supabase_request),sample_package['id'],order_items)

        invoiced_by_item = invoiced_qty_by_order_item_ids(
            [int(item["id"]) for item in order_items]
        )

        # Wspólna pula dla product_id zapobiega wybraniu tego samego stanu
        # kilka razy, gdy produkt występuje w kilku zamówieniach klienta.
        stock_pool = {}
        selection_rows = []
        items = []
        for item in order_items:
            product_id = int(item.get("product_id") or 0)
            # Sample stock was issued atomically in Supabase at handoff. It is
            # already owned by this pack and must not consume availability again.
            reserved = int(item['qty']) if sample_package else 0
            available = stock_pool.setdefault(product_id, max(0, int(item.get("stock_qty") or 0) - held.get(product_id,0)) + reserved)
            ordered_qty = max(0, int(item.get("qty") or 0))
            already_shipped_qty = max(0, int(invoiced_by_item.get(int(item["id"])) or 0))
            remaining_to_ship = max(0, ordered_qty - already_shipped_qty)
            packable_now = min(remaining_to_ship, available)
            pack_qty = packable_now if request.method == "GET" else min(
                packable_now,
                max(0, to_int(request.form.get(f"pack_qty_{item['id']}"), 0)),
            )
            stock_pool[product_id] = available - pack_qty
            source_order = candidate_by_id.get(int(item.get("order_id") or 0), {})
            item["source_order_id"] = int(item.get("order_id") or 0)
            item["source_order_no"] = canonical_order_no(
                source_order.get("id"), source_order.get("created_at"), source_order.get("order_no")
            )
            item["source_order_note"] = norm(source_order.get("note"))
            item["already_shipped_qty"] = already_shipped_qty
            item["remaining_to_ship"] = remaining_to_ship
            item["packable_now"] = packable_now
            item["max_pack_qty"] = packable_now
            item["selected_pack_qty"] = pack_qty
            selection_rows.append(item)
            if pack_qty <= 0:
                continue
            packed_item = dict(item)
            packed_item["qty"] = pack_qty
            items.append(packed_item)

        def render_selection(message=None, status=200):
            tpl = r"""
            {% extends "base.html" %}{% block content %}
              <div class="card">
                <div class="flex"><div><h1 style="margin:0 0 8px;">Wybierz zawartość paczki</h1>
                  <div class="muted">Po zatwierdzeniu przejdziesz do faktury z wybranymi pozycjami. Wybór kuriera nastąpi po jej wystawieniu.</div>
                </div><a class="btn right" href="{{ url_for('order_view', order_id=order_id) }}">← Zamówienie</a></div>
              </div>
              {% if packing_error %}<div class="card" role="alert"><h2>Nie zakończono zapisu listy pakowej</h2><p>{{ packing_error }}</p><p>Wybrane ilości pozostają w formularzu poniżej.</p></div>{% endif %}
              <div class="card"><form method="post">
                <input type="hidden" name="carrier" value="{{ carrier }}">
                <input type="hidden" name="packing_form_version" value="{{ packing_form_version }}">
                <table><thead><tr><th>Zamówienie</th><th>Notatka</th><th>SKU</th><th>Model / nazwa</th><th>Zamówiono</th><th>Dostępne do paczki</th><th>Pakuj</th></tr></thead><tbody>
                {% for item in rows %}<tr>
                  <td><b>{{ item.source_order_no }}</b></td><td>{{ item.source_order_note or '-' }}</td>
                  <td><b>{{ item.sku }}</b></td><td>{{ item.model or item.name or '' }}</td>
                  <td>{{ item.qty }}</td><td>{{ item.max_pack_qty }}</td>
                  <td><input type="number" min="0" max="{{ item.max_pack_qty }}" name="pack_qty_{{ item.id }}" value="{{ item.selected_pack_qty }}" style="width:110px;"></td>
                </tr>{% endfor %}</tbody></table>
                <button class="btn primary" type="submit" style="margin-top:16px;">
                  {{ 'Dalej: wybierz kuriera' if sample_package else 'Dalej: sprawdź fakturę' }}
                </button>
                {% if sample_package %}<label style="display:block;margin-top:14px"><input type="checkbox" name="catalog_confirmed" value="1" required> Do paczki dołączono drukowany katalog</label>{% endif %}
              </form></div>
            {% endblock %}
            """
            return render_template_string(
                tpl, title="Zawartość paczki", base_url=BASE_URL, db_path=DB_PATH,
                rows=selection_rows, carrier=selected_carrier, order_id=order_id, packing_error=message, packing_form_version=packing_form_version, sample_package=sample_package,
            ), status

        if request.method == "GET":
            if structured:
                preview_items = [
                    {
                        "order_id": int(item["source_order_id"]),
                        "order_number": item["source_order_no"],
                        "order_note": item["source_order_note"],
                        "order_item_id": int(item["id"]),
                        "product_id": int(item.get("product_id") or 0),
                        "sku": item.get("sku") or "",
                        "model": item.get("model") or "",
                        "name": item.get("name") or "",
                        "ordered_qty": max(0, int(item.get("qty") or 0)),
                        "already_shipped_qty": int(item["already_shipped_qty"]),
                        "available_to_package": int(item["packable_now"]),
                        "pack_qty": int(item["selected_pack_qty"]),
                    }
                    for item in selection_rows
                    if int(item["packable_now"]) > 0
                ]
                return {
                    "ok": True,
                    "root_order_id": int(order_id),
                    "customer": norm(order_row["customer_name"]),
                    "candidate_order_ids": candidate_ids,
                    "order_ids": sorted({int(item["order_id"]) for item in preview_items}),
                    "items": preview_items,
                    "total_quantity": sum(int(item["pack_qty"]) for item in preview_items),
                }
            return render_selection()

        # Dopiero zatwierdzenie formularza zapisuje status pakowania.
        if sample_package:
            from architect_sample_shipping import require_complete_pack
            try:
                require_complete_pack(order_items,items)
                if request.form.get('catalog_confirmed') != '1':
                    raise ValueError('Potwierdź dołączenie drukowanego katalogu do paczki.')
            except ValueError as exc:
                return render_selection(str(exc),400)
        if not items:
            return "Wybierz co najmniej jedną sztukę do spakowania", 400

        packed_order_ids = sorted({int(item["source_order_id"]) for item in items})
        packing_state = {
            "root_order_id": int(order_id),
            "order_ids": packed_order_ids,
            "items": [
                [int(item.get("id") or item.get("order_item_id") or 0), int(item.get("qty") or 0)]
                for item in items
                if int(item.get("id") or item.get("order_item_id") or 0) > 0 and int(item.get("qty") or 0) > 0
            ],
        }
        order_no = canonical_order_no(order_row["id"], order_row["created_at"], order_row["order_no"])
        meta = {
            "invoice_no": order_no,
            "document_label_key": "order",
            "buyer_name": norm(order_row["customer_name"]),
            "buyer_email": norm(order_row["customer_email"]),
        }
        if not defer_persistence:
            meta["packing_document_token"] = uuid.uuid4().hex
        # The published PDF is rendered once from the newly saved batch's READ.
        pack_path = None
        if defer_persistence:
            return {
                'ok': True,
                'path': pack_path,
                'order_ids': packed_order_ids,
                'items': items,
                'expected_current': expected_current,
            }

        import sys
        import reconciliation_store
        backend = sys.modules.get('app') or sys.modules['__main__']
        # Reconcile earlier writes before taking the SQLite write lock. The
        # aggregate includes secondary/removed members, not only the URL order.
        try:
            packing_versions.prepare_write_evidence(backend, [order_id, *packed_order_ids])
        except Exception as exc:
            app.logger.warning('PACKING_RECONCILIATION_PREPARE order_id=%s error=%s', order_id, exc)
            return render_selection(
                'Nie udało się dokończyć wcześniejszego zapisu danych realizacji. '
                'Nowa lista nie została zapisana. Ponów zapis; jeśli komunikat wróci, '
                'wcześniejszy zapis wymaga sprawdzenia.',
                409 if isinstance(exc, ValueError) else 503)

        # Publish batch, allocations, documents and statuses atomically. Keep
        # the pending-write guard active for a write racing the preflight.
        packing_db = conn()
        try:
            packing_db.execute("BEGIN IMMEDIATE")
            submitted_version = request.form.get('packing_form_version')
            if submitted_version is not None and submitted_version != packing_correction.form_version(packing_db, order_id):
                raise packing_versions.PackingConflict('Formularz pochodzi ze starszej karty. Odśwież i sprawdź ilości.')
            packing_state["batch_id"] = packing_versions.publish(
                backend, packing_db, order_id, items, pack_path,
                expected_current=expected_current)
            packing_result = mark_orders_packed_transaction(
                packing_db,
                packed_order_ids,
                packing_items=items,
            )
            pack_path = packing_versions.batch_result(packing_db, packing_state['batch_id'])['document_path']
            packing_db.commit()
        except (packing_versions.PackingConflict, reconciliation_store.ReconciliationPending) as exc:
            packing_db.rollback()
            app.logger.warning('PACKING_RECONCILIATION_CONFLICT order_id=%s error=%s', order_id, exc)
            return render_selection('Dane realizacji zmieniły się podczas zapisu. '
                                    'Nowa lista nie została zapisana. Sprawdź wybór i ponów zapis.', 409)
        except Exception:
            packing_db.rollback()
            raise
        finally:
            packing_db.close()
        session["latest_packing_selection"] = packing_state
        try:
            packing_versions.sync_evidence(backend, packed_order_ids)
        except Exception as exc:
            app.logger.warning('PACKING_RECONCILIATION_PUBLISH order_id=%s batch_id=%s error=%s',
                               order_id, packing_state['batch_id'], exc)
            return render_selection('Lista jest zapisana lokalnie, ale jej synchronizacja nie została potwierdzona. '
                                    'Ponów zapis z tymi samymi ilościami, aby dokończyć tę listę. '
                                    'Faktura nie została jeszcze wystawiona.',
                                    409 if isinstance(exc, ValueError) else 503)
        if sample_package:
            # Use the existing durable packing sync, without a B2B sales e-mail.
            if supabase_enabled():
                sync_local_rows_to_supabase('orders','id',packed_order_ids)
        else:
            complete_orders_packed_side_effects(packing_result, packing_path=pack_path)
        if structured:
            return {'ok': True, 'path': pack_path, 'batch_id': packing_state['batch_id'], 'order_ids': packed_order_ids}
        filename_suffix = "_zbiorcza" if len(packed_order_ids) > 1 else ""
        if selected_carrier in {"inpost", "pending"}:
            session[f"inpost_pack_path_{order_id}"] = pack_path
            # Listę pakową potwierdza faktura. Dopiero jej zapis prowadzi do
            # tworzenia etykiety, więc nie można ominąć rozliczenia stanu.
            return redirect(url_for("order_packing_list_download_admin", order_id=order_id, after_invoice="1")) if sample_package else redirect(url_for("order_invoice", order_id=order_id, from_packing="1"))
        return send_file(
            pack_path,
            mimetype="application/pdf",
            as_attachment=True,
            download_name=f"{safe_filename(order_no)}{filename_suffix}_lista_pakowania.pdf",
        )


    @app.route("/orders/<int:order_id>/packing-list", methods=["GET", "POST"])
    def order_packing_list_download_admin(order_id):
        from fulfillment_operations import ui_write
        if request.method == 'POST':
            if not request.form.get('packing_form_version'):
                return 'Ten formularz pochodzi ze starszej wersji. Odśwież stronę pakowania i sprawdź ilości przed zapisem.', 409
            with ui_write(order_id):
                return order_packing_list_download_admin_service(order_id, request=request, session=session)
        return order_packing_list_download_admin_service(order_id, request=request, session=session)




    @app.get("/invoices/<int:invoice_id>/packing-list")
    def invoice_packing_list_download_admin(invoice_id):
        import packing_versions, packing_history, sys
        backend = sys.modules.get('app') or sys.modules['__main__']
        try:
            path, _result = packing_versions.document(backend, {'invoice_id': invoice_id, 'current': True})
        except (packing_versions.PackingConflict, packing_history.PackingHistoryError) as exc:
            return str(exc), 409
        return send_file(path, mimetype='application/pdf', as_attachment=True,
                         download_name=os.path.basename(path))



    exported = {'persist_inpost_result': persist_inpost_result, 'order_packing_list_download_admin_service': order_packing_list_download_admin_service, 'order_inpost_create_service': order_inpost_create_service, 'order_inpost_create': order_inpost_create, 'order_inpost_label': order_inpost_label, 'inpost_dispatch_order': inpost_dispatch_order, 'order_mark_shipped': order_mark_shipped, 'order_packing_list_download_admin': order_packing_list_download_admin, 'invoice_packing_list_download_admin': invoice_packing_list_download_admin}
    globals().update(exported)
    return exported
