"""Mechanically extracted Flask routes; business logic is unchanged."""

import architect_order_email

def register_routes(context):
    globals().update(context)
    import sys
    import architect_order_cancellation
    architect_order_cancellation.register(sys.modules[app.import_name])

    @app.route('/maintenance/packing-storage', methods=['GET', 'POST'])
    def packing_storage_maintenance():
        # Existing admin session and CSRF gate apply; intentionally no sidebar entry.
        import reconciliation_migration, sys
        if request.method == 'POST':
            reconciliation_migration.start(sys.modules[app.import_name])
            return redirect(url_for('packing_storage_maintenance'))
        return render_template_string('''{% extends "base.html" %}{% block content %}
          <div class="card"><h1>Magazyn dokumentów</h1><p>Przeniesienie zapisanych PDF-ów do prywatnego magazynu plików.
          Historia, ilości i powiązania dokumentów zostają zachowane. Przed zmianą powstaje sprawdzona kopia bezpieczeństwa.</p>
          <p>Stan: {{ state.state }} · Przeniesione: {{ state.converted }} · Bez zmian: {{ state.unchanged }} · Równoczesne zmiany: {{ state.conflicts }}</p>
          {% if state.error %}<p>{{ state.error }}</p>{% endif %}
          {% if state.state != 'running' %}<form method="post"><button class="btn primary">Przenieś dokumenty</button></form>{% endif %}
          <a class="btn" href="{{ url_for('packing_storage_maintenance') }}">Odśwież wynik</a></div>
          {% endblock %}''', title='Magazyn dokumentów', state=reconciliation_migration.status())


    @app.get("/orders/stock-issue-audit")
    def stock_issue_audit():
        maybe_pull_shared_from_supabase(force=True)
        c = conn()
        try:
            rows = missed_stock_issue_candidates(c.cursor())
        finally:
            c.close()
        tpl = r"""
        {% extends "base.html" %}
        {% block content %}
          <div class="card">
            <div class="flex">
              <div>
                <h1 style="margin:0 0 8px;">Audyt wydań magazynowych</h1>
                <div class="muted">Wysłane pełne zamówienia, które nadal nie mają potwierdzonego zdjęcia stanu.</div>
              </div>
              <a class="btn right" href="{{ url_for('orders') }}">← Zamówienia</a>
            </div>
          </div>
          <div class="card">
            <div class="flex" style="margin-bottom:16px;">
              <div><b>Znaleziono: {{ rows|length }}</b>{% if rows %}<div class="muted">Zakres: {{ rows[0]['shipped_at'] }} – {{ rows[-1]['shipped_at'] }}</div>{% endif %}</div>
              {% if rows %}
              <form class="right" method="post" action="{{ url_for('stock_issue_repair') }}" onsubmit="return confirm('Odjąć ze stanu wszystkie pozycje z {{ rows|length }} wykazanych zamówień?');">
                <button class="btn danger" type="submit">Napraw wykazane stany</button>
              </form>
              {% endif %}
            </div>
            {% if request.args.get('repaired') %}<div class="badge" style="margin-bottom:14px;">Naprawiono zamówienia: {{ request.args.get('repaired') }}</div>{% endif %}
            <table>
              <thead><tr><th>Zamówienie</th><th>Status</th><th>Wysłano</th><th>Sztuki</th><th>Pozycje</th></tr></thead>
              <tbody>
              {% for row in rows %}
                <tr><td><a href="{{ url_for('order_view', order_id=row['id']) }}"><b>{{ canonical_order_no(row['id'], row['created_at'], row['order_no']) }}</b></a></td><td>{{ order_status_label(row['status']) }}</td><td>{{ row['shipped_at'] }}</td><td><b>{{ row['item_qty'] }}</b></td><td>{{ row['items_label'] }}</td></tr>
              {% endfor %}
              {% if not rows %}<tr><td colspan="5" class="muted">Brak wysłanych zamówień wymagających naprawy.</td></tr>{% endif %}
              </tbody>
            </table>
          </div>
        {% endblock %}
        """
        return render_template_string(tpl, title="Audyt wydań", base_url=BASE_URL, db_path=DB_PATH, rows=rows, canonical_order_no=canonical_order_no, order_status_label=order_status_label)




    @app.post("/orders/stock-issue-audit/repair")
    def stock_issue_repair():
        maybe_pull_shared_from_supabase(force=True)
        c = conn()
        changed_orders = []
        changed_products = []
        try:
            cur = c.cursor()
            for row in missed_stock_issue_candidates(cur):
                product_ids = issue_order_stock(cur, int(row["id"]))
                if product_ids:
                    changed_orders.append(int(row["id"]))
                    changed_products.extend(product_ids)
            c.commit()
        except Exception:
            c.rollback()
            raise
        finally:
            c.close()
        if supabase_enabled():
            if changed_orders:
                sync_local_rows_to_supabase("orders", "id", changed_orders)
            if changed_products:
                sync_local_rows_to_supabase("stock", "product_id", sorted(set(changed_products)))
        return redirect(url_for("stock_issue_audit", repaired=len(changed_orders)))




    @app.get("/orders")
    def orders():
        maybe_pull_shared_from_supabase(required=True)
        q = norm(request.args.get("q"))
        tab = norm(request.args.get("tab")) or "new"
        ready_today = norm(request.args.get("ready_today")) == "1"
        created_today = norm(request.args.get("created_today")) == "1"
        issued_today = norm(request.args.get("issued_today")) == "1"
        if tab not in {"new", "issued", "realized", "all"}:
            tab = "new"

        c = conn()
        cur = c.cursor()

        cur.execute("""
          SELECT
            SUM(CASE WHEN LOWER(COALESCE(status,''))='completed' THEN 1 ELSE 0 END) AS completed_count,
            SUM(CASE WHEN LOWER(COALESCE(status,'')) IN ('in_delivery','issued')
              OR (COALESCE(warehouse_issued,0)=1 AND LOWER(COALESCE(status,'')) NOT IN ('completed','cancelled'))
              THEN 1 ELSE 0 END) AS issued_count,
            SUM(CASE WHEN COALESCE(warehouse_issued,0)=0
              AND LOWER(COALESCE(status,'')) NOT IN ('in_delivery','issued','completed','cancelled')
              THEN 1 ELSE 0 END) AS to_issue_count
          FROM orders
        """)
        stats_row = cur.fetchone()
        order_stats = {
            "completed": int(stats_row["completed_count"] or 0),
            "issued": int(stats_row["issued_count"] or 0),
            "to_issue": int(stats_row["to_issue_count"] or 0),
        }

        where_parts = []
        params = []

        if tab == "new":
            where_parts.append("COALESCE(o.warehouse_issued,0)=0")
            where_parts.append("LOWER(COALESCE(o.status,'')) NOT IN ('in_delivery','issued','completed','cancelled')")
        elif tab == "issued":
            where_parts.append("(LOWER(COALESCE(o.status,'')) IN ('in_delivery','issued') OR (COALESCE(o.warehouse_issued,0)=1 AND LOWER(COALESCE(o.status,'')) NOT IN ('completed','cancelled')))")
        elif tab == "realized":
            where_parts.append("LOWER(COALESCE(o.status,''))='completed'")

        if created_today:
            where_parts.append("date(o.created_at)=date('now','localtime')")
        if issued_today:
            where_parts.append("""EXISTS (
              SELECT 1 FROM invoice_allocations ia
              WHERE ia.order_id=o.id AND date(ia.created_at)=date('now','localtime')
              UNION ALL
              SELECT 1 FROM invoices i
              WHERE i.order_id=o.id AND date(i.created_at)=date('now','localtime')
                AND NOT EXISTS (SELECT 1 FROM invoice_allocations ia2 WHERE ia2.invoice_id=i.id)
            )""")

        if q:
            where_parts.append("(order_no LIKE ? OR customer_name LIKE ?)")
            like = f"%{q}%"
            params.extend([like, like])

        where_sql = (" WHERE " + " AND ".join(where_parts)) if where_parts else ""
        sql = f"""
          SELECT o.*,
                 COALESCE((
                   SELECT SUM(oi.qty * COALESCE(oi.unit_net_price, pr.net_price, 0))
                   FROM order_items oi
                   LEFT JOIN products p ON p.id=oi.product_id
                   LEFT JOIN pricing pr ON (TRIM(LOWER(pr.model)) = TRIM(LOWER(p.model)) OR TRIM(LOWER(pr.model)) = TRIM(LOWER(p.sku)))
                   WHERE oi.order_id=o.id
                 ), 0) AS order_value_net,
                 CASE WHEN EXISTS (
                   SELECT 1
                   FROM order_items oi
                   LEFT JOIN stock s ON s.product_id=oi.product_id
                   WHERE oi.order_id=o.id
                     AND (
                       COALESCE(s.qty,0) + COALESCE((
                         SELECT SUM(ci.qty)
                         FROM china_items ci
                         JOIN china_packages cp ON cp.id=ci.package_id
                         WHERE ci.product_id=oi.product_id
                           AND cp.status IN ('ordered', 'shipped', 'problem')
                       ),0)
                     ) < oi.qty
                 ) THEN 1 ELSE 0 END AS has_shortage
          FROM orders o
          {where_sql}
          ORDER BY o.id DESC
          LIMIT 300
        """
        cur.execute(sql, tuple(params))
        rows = [dict(r) for r in cur.fetchall()]

        visible_open_ids = sorted([r["id"] for r in rows if int(r.get("warehouse_issued") or 0) == 0 and norm(r["status"]).lower() in CURRENT_ORDER_STATUSES])
        if visible_open_ids:
            status_ph = ",".join(["?"] * len(CURRENT_ORDER_STATUSES))
            cur.execute(f"SELECT id FROM orders WHERE COALESCE(warehouse_issued,0)=0 AND LOWER(COALESCE(status,'')) IN ({status_ph}) AND id<=? ORDER BY id", (*sorted(CURRENT_ORDER_STATUSES), visible_open_ids[-1]))
            open_order_ids = [int(r["id"]) for r in cur.fetchall()]

            ph = ",".join(["?"] * len(open_order_ids))
            cur.execute(f"""
              SELECT oi.order_id, oi.product_id,
                     SUM(MAX(0, oi.qty - COALESCE((
                       SELECT SUM(ia.qty) FROM invoice_allocations ia
                       WHERE ia.order_item_id=oi.id
                     ),0))) AS qty
              FROM order_items oi
              WHERE oi.order_id IN ({ph})
              GROUP BY oi.order_id, oi.product_id
            """, tuple(open_order_ids))
            demand_rows = cur.fetchall()

            by_order = {}
            product_ids = set()
            for dr in demand_rows:
                oid = int(dr["order_id"])
                pid = int(dr["product_id"])
                qty = int(dr["qty"])
                by_order.setdefault(oid, []).append((pid, qty))
                product_ids.add(pid)

            pool_stock = {}
            pool_delivery = {}
            if product_ids:
                pph = ",".join(["?"] * len(product_ids))
                cur.execute(f"""
                  SELECT p.id AS product_id,
                         COALESCE(s.qty,0) AS stock_qty,
                         COALESCE((
                           SELECT SUM(ci.qty)
                           FROM china_items ci
                           JOIN china_packages cp ON cp.id=ci.package_id
                           WHERE ci.product_id=p.id
                             AND cp.status IN ('ordered', 'shipped', 'problem')
                         ),0) AS in_delivery_qty
                  FROM products p
                  LEFT JOIN stock s ON s.product_id=p.id
                  WHERE p.id IN ({pph})
                """, tuple(product_ids))
                for pr in cur.fetchall():
                    pid = int(pr["product_id"])
                    pool_stock[pid] = int(pr["stock_qty"])
                    pool_delivery[pid] = int(pr["in_delivery_qty"])

            has_shortage = {oid: 0 for oid in open_order_ids}
            for oid in open_order_ids:
                for pid, need0 in by_order.get(oid, []):
                    need = int(need0)
                    stock_now = pool_stock.get(pid, 0)
                    from_stock = min(stock_now, need)
                    pool_stock[pid] = stock_now - from_stock
                    need -= from_stock

                    delivery_now = pool_delivery.get(pid, 0)
                    from_delivery = min(delivery_now, need)
                    pool_delivery[pid] = delivery_now - from_delivery
                    need -= from_delivery

                    if need > 0:
                        has_shortage[oid] = 1

            for r in rows:
                if norm(r["status"]).lower() in CURRENT_ORDER_STATUSES:
                    r["has_shortage"] = has_shortage.get(r["id"], 0)
                else:
                    r["has_shortage"] = 0

        if ready_today:
            # Dokladnie ten sam warunek co na kafelku pulpitu: cale zamowienie
            # musi miescic sie w fizycznym stanie. Towar w drodze nie wystarcza.
            status_ph = ",".join(["?"] * len(CURRENT_ORDER_STATUSES))
            cur.execute(f"""
              SELECT o.id, o.created_at, oi.product_id,
                     SUM(MAX(0, oi.qty - COALESCE((
                       SELECT SUM(ia.qty) FROM invoice_allocations ia
                       WHERE ia.order_item_id=oi.id
                     ),0))) AS required_qty
              FROM orders o
              JOIN order_items oi ON oi.order_id=o.id
              WHERE LOWER(COALESCE(o.status,'')) IN ({status_ph})
                AND COALESCE(o.warehouse_issued,0)=0
              GROUP BY o.id, oi.product_id
              HAVING required_qty > 0
              ORDER BY o.created_at, o.id, oi.product_id
            """, tuple(sorted(CURRENT_ORDER_STATUSES)))
            ready_demand = [dict(r) for r in cur.fetchall()]
            cur.execute("SELECT product_id, MAX(0, COALESCE(qty,0)) AS qty FROM stock")
            ready_stock = {int(r["product_id"]): int(r["qty"] or 0) for r in cur.fetchall()}
            ready_orders = {}
            for demand in ready_demand:
                oid = int(demand["id"])
                ready_orders.setdefault(oid, []).append(
                    (int(demand["product_id"]), int(demand["required_qty"] or 0))
                )
            ready_ids = set()
            for oid, needs in ready_orders.items():
                if needs and all(ready_stock.get(pid, 0) >= qty for pid, qty in needs):
                    ready_ids.add(oid)
                    for pid, qty in needs:
                        ready_stock[pid] = ready_stock.get(pid, 0) - qty
            rows = [r for r in rows if int(r["id"]) in ready_ids]

        c.close()

        tpl = r"""
        {% extends "base.html" %}
        {% block content %}
          {% if request.args.get('removed_from_active') == '1' %}<div class="card" role="status">Zamówienie zdjęto z aktywnej listy. Powiązana historia została zachowana.</div>{% endif %}
          <style>
            .order-stat-card{position:relative;display:flex;align-items:center;gap:16px;min-height:122px;text-decoration:none;color:inherit;cursor:pointer;overflow:hidden;transition:transform .15s ease,box-shadow .15s ease,border-color .15s ease;background:#fff;}
            .order-stat-card::after{content:'›';position:absolute;right:22px;top:50%;transform:translateY(-50%);font-size:30px;font-weight:400;opacity:.34;}
            .order-stat-card:hover{transform:translateY(-3px);box-shadow:0 16px 34px rgba(24,45,84,.14);}
            .order-stat-card:focus-visible{outline:3px solid rgba(79,111,235,.28);outline-offset:2px;}
            .order-stat-icon{display:grid;place-items:center;flex:0 0 50px;width:50px;height:50px;border-radius:15px;font-size:22px;font-weight:900;}
            .order-stat-copy{min-width:0;padding-right:34px;}.order-stat-label{font-weight:750;}.order-stat-value{font-size:34px;font-weight:850;line-height:1;margin-top:10px;}.order-stat-hint{font-size:12px;margin-top:7px;color:#71809f;}
            .order-stat-card.completed{border-color:#cdebdc;background:linear-gradient(135deg,#fff 45%,#effaf4)}.order-stat-card.completed .order-stat-icon{background:#dcf7e8;color:#08744d;}
            .order-stat-card.issued{border-color:#d8e2ff;background:linear-gradient(135deg,#fff 45%,#f0f4ff)}.order-stat-card.issued .order-stat-icon{background:#e1e9ff;color:#3156c7;}
            .order-stat-card.to-issue{border-color:#f4dfad;background:linear-gradient(135deg,#fff 45%,#fff8e8)}.order-stat-card.to-issue .order-stat-icon{background:#ffefc7;color:#9a6200;}
            .order-stat-card.active{border-width:2px;box-shadow:0 12px 28px rgba(24,45,84,.14);}.order-stat-card.active::after{opacity:.75;}
            .orders-toolbar{display:flex;align-items:center;gap:10px;justify-content:flex-end;margin-bottom:12px;}.orders-toolbar .all-orders{margin-right:auto;}
            @media(max-width:760px){.order-stat-card{min-height:104px}.orders-toolbar{align-items:stretch;flex-direction:column}.orders-toolbar .all-orders{margin-right:0}}
          </style>
          <div class="grid3">
            <a class="card order-stat-card completed {% if tab=='realized' %}active{% endif %}" href="{{ url_for('orders', tab='realized') }}" aria-label="Pokaż zrealizowane zamówienia" {% if tab=='realized' %}aria-current="page"{% endif %}>
              <div class="order-stat-icon">✓</div><div class="order-stat-copy"><div class="order-stat-label">Zrealizowane łącznie</div><div class="order-stat-value">{{ order_stats.completed }}</div><div class="order-stat-hint">Pokaż zakończone</div></div>
            </a>
            <a class="card order-stat-card issued {% if tab=='issued' %}active{% endif %}" href="{{ url_for('orders', tab='issued') }}" aria-label="Pokaż wydane zamówienia" {% if tab=='issued' %}aria-current="page"{% endif %}>
              <div class="order-stat-icon">⇢</div><div class="order-stat-copy"><div class="order-stat-label">Wydane</div><div class="order-stat-value">{{ order_stats.issued }}</div><div class="order-stat-hint">Pokaż wydane</div></div>
            </a>
            <a class="card order-stat-card to-issue {% if tab=='new' %}active{% endif %}" href="{{ url_for('orders', tab='new') }}" aria-label="Pokaż zamówienia do wydania" {% if tab=='new' %}aria-current="page"{% endif %}>
              <div class="order-stat-icon">○</div><div class="order-stat-copy"><div class="order-stat-label">Do wydania</div><div class="order-stat-value">{{ order_stats.to_issue }}</div><div class="order-stat-hint">Pokaż oczekujące</div></div>
            </a>
          </div>
          <div class="card">
            <div class="orders-toolbar">
              <a class="btn all-orders {% if tab=='all' %}primary{% endif %}" href="{{ url_for('orders', tab='all') }}">Wszystkie zamówienia</a>
              <a class="btn" href="{{ url_for('stock_issue_audit') }}">Audyt wydań</a>
              <a class="btn primary" href="{{ url_for('order_new') }}">+ Nowe zamówienie</a>
            </div>
            <form method="get" class="grid3">
              <input type="hidden" name="tab" value="{{ tab }}">
              <input name="q" value="{{ q }}" placeholder="Szukaj: numer zamĂłwienia lub klient">
              <button class="btn primary" type="submit">Szukaj</button>
              <a class="btn" href="{{ url_for('orders', tab=tab) }}">WyczyĹ›Ä‡</a>
            </form>
          </div>

          <style>
            .st-unconfirmed{background:#ef4444;color:#fff;border-color:#ef4444;}
            .st-confirmed{background:#16a34a;color:#fff;border-color:#16a34a;}
            .st-delivery{background:#2563eb;color:#fff;border-color:#2563eb;}
            .st-issued{background:#6b7280;color:#fff;border-color:#6b7280;}
          </style>

          <div class="card">
            <table>
              <thead>
                <tr><th>Nr</th><th>Klient</th><th>Status</th><th>WartoĹ›Ä‡ netto</th><th>Data</th><th>Akcje</th></tr>
              </thead>
              <tbody>
                {% for r in rows %}
                  <tr {% if tab == 'new' and (r['has_shortage'] or r['status'] in ['new','pending','unconfirmed']) %}style="background:#ffe7e7;"{% endif %}>
                    <td><b>{{ order_display_no(r['id'], r['created_at'], r['order_no'], r['note']) }}</b></td>
                    <td>{{ r['customer_name'] }}</td>
                    <td><span class="badge {{ order_status_css(r['status']) }}">{{ order_status_label(r['status']) }}</span></td>
                    <td><span class="badge">{{ "%.2f"|format(r['order_value_net']) }} {{ r['currency'] or 'PLN' }}</span></td>
                    <td class="muted">{{ r['created_at'] }}</td>
                    <td class="flex">
                      <a class="btn" href="{{ url_for('order_view', order_id=r['id']) }}">SzczegĂłĹ‚y</a>
                      {% if r['status'] != 'issued' %}
                        <a class="btn" href="{{ url_for('order_label', order_id=r['id']) }}">Etykieta 30x50</a>
                        <form method="post" action="{{ url_for('order_delete', order_id=r['id']) }}" onsubmit="return confirm('UsunÄ…Ä‡ zamĂłwienie?')">
                          <button class="btn danger" type="submit">UsuĹ„</button>
                        </form>
                      {% else %}
                        <span class="muted">PodglÄ…d</span>
                      {% endif %}
                    </td>
                  </tr>
                {% endfor %}
                {% if not rows %}
                  <tr><td colspan="5" class="muted">Brak zamĂłwieĹ„.</td></tr>
                {% endif %}
              </tbody>
            </table>
          </div>
        {% endblock %}
        """
        return render_template_string(tpl, title="ZamĂłwienia", base_url=BASE_URL, db_path=DB_PATH, rows=rows, q=q, tab=tab, order_stats=order_stats, order_status_label=order_status_label, order_status_css=order_status_css, canonical_order_no=canonical_order_no)



    @app.get("/orders/new")
    def order_new():
        maybe_pull_shared_from_supabase()
        c = conn()
        cur = c.cursor()
        cur.execute("SELECT id, sku, model, name FROM products WHERE COALESCE(archived,0)=0 ORDER BY sku LIMIT 5000")
        products_rows = cur.fetchall()
        cur.execute("SELECT id, name, address, phone, email, nip FROM customers ORDER BY name")
        customers_rows = cur.fetchall()
        c.close()

        tpl = r"""
        {% extends "base.html" %}
        {% block content %}
          <div class="card">
            <h1>Nowe zamĂłwienie</h1>
            <div class="muted">Produkty wybierasz z bazy. Przy wyborze pokazuje stan magazynowy.</div>
          </div>

          <div class="card">
            <form method="post" action="{{ url_for('order_create') }}">
              <div class="row">
                <div>
                  <label class="muted small">Wybierz staĹ‚ego klienta (opcjonalnie)</label>
                  <select id="customerSelect" name="customer_id" onchange="fillCustomer(this.value)">
                    <option value="">-- rÄ™cznie / nowy klient --</option>
                    {% for c in customers %}
                      <option value="{{ c['id'] }}">{{ c['name'] }}</option>
                    {% endfor %}
                  </select>
                </div>
                <div class="muted">Po wyborze pola klienta zostanÄ… automatycznie uzupeĹ‚nione.</div>
              </div>

              <div class="row">
                <div>
                  <label class="muted small">ZamawiajÄ…cy (nazwa firmy / osoba)</label>
                  <input name="customer_name" required>
                </div>
                <div>
                  <label class="muted small">Telefon</label>
                  <input name="customer_phone">
                </div>
              </div>

              <div class="row" style="margin-top:10px;">
                <div>
                  <label class="muted small">Adres (na etykietÄ™)</label>
                  <textarea name="customer_address" placeholder="Ulica, kod, miasto, kraj"></textarea>
                </div>
                <div>
                  <label class="muted small">Email</label>
                  <input name="customer_email">
                  <div style="height:10px;"></div>
                  <label class="muted small">Adres WysyĹ‚ki</label>
                  <input name="note">
                </div>
              </div>

              <div class="line"></div>

              <div class="flex">
                <h2 style="margin:0;">Pozycje zamĂłwienia</h2>
                <button class="btn" onclick="addItemRow(); return false;">+ Dodaj pozycjÄ™</button>
              </div>

              <div id="itemsContainer" style="margin-top:10px;"></div>

              <template id="itemRowTpl">
                <div class="items-row card" style="margin:10px 0;">
                  <div>
                    <label class="muted small">Produkt (SKU)</label>
                    <select name="product_id[]" onchange="refreshStock(this.value, this.dataset.stockTarget)" data-stock-target="">
                      <option value="">-- wybierz --</option>
                      {% for p in products %}
                        <option value="{{ p['id'] }}">{{ p['sku'] }}{% if p['model'] %} â€˘ {{ p['model'] }}{% endif %}{% if p['name'] %} â€˘ {{ p['name'] }}{% endif %}</option>
                      {% endfor %}
                    </select>
                  </div>
                  <div>
                    <label class="muted small">IloĹ›Ä‡</label>
                    <input name="qty[]" value="1">
                  </div>
                  <div>
                    <label class="muted small">Stan</label>
                    <div class="badge" id="">-</div>
                  </div>
                  <div class="flex" style="align-items:flex-end;">
                    <button class="btn danger" onclick="removeRow(this); return false;">UsuĹ„</button>
                  </div>
                </div>
              </template>

              <div class="line"></div>
              <button class="btn primary" type="submit">Zapisz zamĂłwienie</button>
              <a class="btn" href="{{ url_for('orders') }}">Anuluj</a>
            </form>
          </div>

    <script>
    // po dodaniu wiersza trzeba podpiÄ…Ä‡ ID na badge (stan)
    function addItemRow(){
      const tpl = document.getElementById("itemRowTpl");
      const container = document.getElementById("itemsContainer");
      const node = tpl.content.cloneNode(true);

      // znajdĹş select i badge w nowo wstawionym wierszu
      const wrap = node.querySelector(".items-row");
      const select = wrap.querySelector("select");
      const badge = wrap.querySelector(".badge");

      const id = "stock_" + Math.random().toString(36).slice(2);
      badge.id = id;
      select.dataset.stockTarget = id;

      container.appendChild(node);
    }

    addItemRow(); // startowo 1 pozycja

    const customersData = {{ customers_json|safe }};
    function fillCustomer(customerId){
      if(!customerId || !customersData[customerId]) return;
      const c = customersData[customerId];
      document.querySelector('input[name="customer_name"]').value = c.name || '';
      document.querySelector('textarea[name="customer_address"]').value = c.address || '';
      document.querySelector('input[name="customer_phone"]').value = c.phone || '';
      document.querySelector('input[name="customer_email"]').value = c.email || '';
    }
    </script>

        {% endblock %}
        """
        customers_json = {
            str(r["id"]): {
                "name": r["name"],
                "address": r["address"],
                "phone": r["phone"],
                "email": r["email"],
            }
            for r in customers_rows
        }
        return render_template_string(
            tpl,
            title="Nowe zamĂłwienie",
            base_url=BASE_URL,
            db_path=DB_PATH,
            products=products_rows,
            customers=customers_rows,
            customers_json=json.dumps(customers_json, ensure_ascii=False)
        )



    @app.post("/orders/create")
    def order_create():
        customer_id = to_int(request.form.get("customer_id"), 0)
        customer_name = norm(request.form.get("customer_name"))
        if not customer_name:
            return "Brak zamawiajÄ…cego", 400

        customer_address = norm(request.form.get("customer_address"))
        customer_phone = norm(request.form.get("customer_phone"))
        customer_email = norm(request.form.get("customer_email"))
        note = norm(request.form.get("note"))

        product_ids = request.form.getlist("product_id[]")
        qtys = request.form.getlist("qty[]")

        items = []
        for pid, q in zip(product_ids, qtys):
            pid = to_int(pid, 0)
            qty = to_int(q, 0)
            if pid > 0 and qty > 0:
                items.append((pid, qty))

        if not items:
            return "Dodaj minimum 1 pozycjÄ™", 400

        price_list = "pln"
        if customer_id > 0:
            if supabase_enabled():
                customer_rows = supabase_request(
                    "/rest/v1/customers",
                    params={"select": "id,price_list", "id": f"eq.{customer_id}", "limit": 1},
                    timeout=15,
                ) or []
                if not customer_rows:
                    return "Nie znaleziono wybranego klienta", 400
                price_list = normalize_client_price_list(customer_rows[0].get("price_list"))
            else:
                c = conn()
                try:
                    customer = c.execute("SELECT price_list FROM customers WHERE id=?", (customer_id,)).fetchone()
                finally:
                    c.close()
                if not customer:
                    return "Nie znaleziono wybranego klienta", 400
                price_list = normalize_client_price_list(customer["price_list"])
        currency = price_list_currency(price_list)
        priced_items = items
        if price_list == "eu_eur":
            c = conn()
            try:
                product_by_id = {}
                for pid, _ in items:
                    product = c.execute("SELECT sku FROM products WHERE id=?", (pid,)).fetchone()
                    if not product:
                        return f"Nie znaleziono produktu ID {pid}", 400
                    product_by_id[pid] = product["sku"]
                if supabase_enabled():
                    sku_filter = ",".join(json.dumps(sku, ensure_ascii=False) for sku in sorted(set(product_by_id.values())))
                    price_rows = supabase_request(
                        "/rest/v1/pricing_eur",
                        params={"select": "sku,price_eur,uvp_eur", "sku": f"in.({sku_filter})", "limit": len(product_by_id)},
                        timeout=15,
                    ) or []
                else:
                    price_rows = [dict(row) for row in c.execute("SELECT sku,price_eur,uvp_eur FROM pricing_eur")]
            finally:
                c.close()
            prices_by_sku = {norm(row["sku"]).casefold(): row for row in price_rows}
            priced_items = []
            for pid, qty in items:
                sku = product_by_id[pid]
                price = prices_by_sku.get(norm(sku).casefold())
                unit_net = money_float(price.get("price_eur")) if price else 0
                if unit_net <= 0:
                    return f"Brak ceny w cenniku EUR dla SKU {sku}", 400
                priced_items.append({
                    "product_id": pid,
                    "qty": qty,
                    "unit_net_price": unit_net,
                    "unit_gross_price": unit_net,
                    "unit_retail_price": money_float(price.get("uvp_eur")),
                    "currency": "EUR",
                })

        if supabase_enabled():
            oid = remote_first_create_order(
                customer_id if customer_id > 0 else None, customer_name, customer_address,
                customer_phone, customer_email, note, priced_items,
                price_list=price_list, currency=currency,
            )
        else:
            c = conn()
            cur = c.cursor()
            created_at = now_iso()
            cur.execute("""
              INSERT INTO orders(order_no, customer_id, customer_name, customer_address, customer_phone, customer_email, status, note, created_at, qr_data_url, price_list, currency)
              VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
            """, ("TEMP", customer_id if customer_id > 0 else None, customer_name, customer_address, customer_phone, customer_email, "new", note, created_at, "", price_list, currency))
            oid = cur.lastrowid

            order_no = make_order_no(oid, created_at)
            qr_data_url = ""
            cur.execute("UPDATE orders SET order_no=?, qr_data_url=? WHERE id=?", (order_no, qr_data_url, oid))

            for item in priced_items:
                if isinstance(item, dict):
                    pid, qty = item["product_id"], item["qty"]
                else:
                    pid, qty = item
                cur.execute("SELECT sku FROM products WHERE id=?", (pid,))
                p = cur.fetchone()
                if not p:
                    continue
                sku = p["sku"]
                cur.execute("""
                  INSERT INTO order_items(order_id, product_id, sku, qty, unit_net_price, unit_gross_price, unit_retail_price, currency, created_at)
                  VALUES(?,?,?,?,?,?,?,?,?)
                """, (oid, pid, sku, qty,
                      item.get("unit_net_price") if isinstance(item, dict) else None,
                      item.get("unit_gross_price") if isinstance(item, dict) else None,
                      item.get("unit_retail_price") if isinstance(item, dict) else None,
                      currency, now_iso()))

            c.commit()
            c.close()

        try:
            normalize_temp_order_numbers()
        except Exception:
            pass
        return redirect(url_for("order_view", order_id=oid))



    @app.get("/orders/<int:order_id>/packing-documents/<file_hash>")
    def order_saved_packing_document(order_id, file_hash):
        import hashlib
        import io
        import re
        from pathlib import Path
        from flask import send_file
        if not re.fullmatch(r'[0-9a-f]{64}', file_hash):
            abort(404)
        c = conn()
        try:
            document = c.execute('''SELECT d.path,d.file_hash FROM fulfillment_document_history d
                WHERE d.order_id=? AND d.kind='packing_list' AND d.file_hash=?
                AND EXISTS(SELECT 1 FROM packing_allocations a
                           WHERE a.batch_id=d.document_id AND a.order_id=d.order_id) LIMIT 1''',
                (order_id, file_hash)).fetchone()
        finally:
            c.close()
        if not document:
            abort(404)
        try:
            content = Path(document['path']).read_bytes()
        except OSError:
            return 'Zapisany oryginał listy jest chwilowo niedostępny.', 503
        if hashlib.sha256(content).hexdigest() != document['file_hash']:
            return 'Nie udało się potwierdzić oryginału zapisanej listy.', 409
        return send_file(io.BytesIO(content), mimetype='application/pdf', as_attachment=True,
                         download_name=f'lista-pakowa-{order_id}-{file_hash[:12]}.pdf')


    @app.route('/orders/<int:order_id>/packing-correction/<file_hash>', methods=['GET', 'POST'])
    def order_packing_correction(order_id, file_hash):
        import sys
        import packing_correction
        import packing_versions
        backend = sys.modules['app']
        message, info, code = '', None, 200
        try:
            if request.method == 'POST':
                result = packing_correction.send(backend, order_id, file_hash)
                message = result['message']
            info = packing_correction.current(backend, order_id, file_hash)
        except (packing_correction.CorrectionConflict, packing_versions.PackingConflict) as exc:
            message, code = str(exc), 409
        except Exception:
            app.logger.exception('PACKING_CORRECTION order_id=%s', order_id)
            message, code = 'Nie udało się potwierdzić danych lub wyniku wysyłki. Sprawdź połączenie i aktualną listę.', 503
        return render_template_string(r"""{% extends "base.html" %}{% block content %}
          <div class="card"><h1>Wyślij poprawioną listę klientowi</h1>
          {% if message %}<p role="status">{{ message }}</p>{% endif %}
          {% if info %}<p><b>{{ info['package']['customer']['name'] }}</b><br>{{ info['recipient'] }}</p>
          <p>{{ info['package']['orders']|length }} zamówień · <b>{{ info['package']['total_qty'] }} szt.</b></p>
          <p>Klient otrzyma aktualną listę z informacją, że zastępuje ona poprzednią wersję dla tej paczki.</p>
          <p><a class="btn" target="_blank" href="{{ url_for('order_packing_current_print',order_id=order_id,file_hash=file_hash) }}">Sprawdź PDF przed wysłaniem</a></p>
          {% if not info['receipt'] or info['receipt']['status']=='rejected' %}
          <form method="post" onsubmit="this.querySelector('button').disabled=true;this.querySelector('button').textContent='Wysyłanie…';">
          <button class="btn primary" type="submit">Wyślij poprawioną listę klientowi</button></form>
          {% elif not message %}<p>{{ 'Ta poprawiona lista została już przekazana do wysyłki.' if info['receipt']['status']=='accepted' else 'Poprzednia próba wysyłki wymaga sprawdzenia; ponowna wysyłka jest zablokowana.' }}</p>{% endif %}
          {% endif %}<p><a class="btn" href="{{ url_for('order_view',order_id=order_id) }}">Wróć do zamówienia</a></p></div>
          {% endblock %}""", info=info, message=message, order_id=order_id, file_hash=file_hash), code

    @app.get('/orders/<int:order_id>/packing-documents/<file_hash>/print')
    def order_packing_current_print(order_id, file_hash):
        import sys
        import packing_correction
        import packing_versions
        try:
            info = packing_correction.current(sys.modules['app'], order_id, file_hash)
            path = packing_correction.print_current(sys.modules['app'], info)
        except (packing_correction.CorrectionConflict, packing_versions.PackingConflict) as exc:
            return str(exc), 409
        return send_file(path, mimetype='application/pdf', as_attachment=True,
                         download_name=f'lista-pakowa-{order_id}.pdf')

    @app.route('/orders/<int:order_id>/packing-withdraw/<file_hash>', methods=['GET', 'POST'])
    def order_packing_withdraw(order_id, file_hash):
        import sys
        import packing_correction
        message, code, info = '', 200, None
        try:
            if request.method == 'POST':
                message = packing_correction.withdraw(sys.modules['app'], order_id, file_hash)
            else:
                info = packing_correction.current(sys.modules['app'], order_id, file_hash)
        except ValueError as exc:
            message, code = str(exc), 409
        except Exception:
            app.logger.exception('PACKING_WITHDRAW order_id=%s', order_id)
            message, code = 'Nie potwierdzono wycofania listy w chmurze. Sprawdź aktualny stan przed dalszym pakowaniem.', 503
        return render_template_string(r"""{% extends "base.html" %}{% block content %}
          <div class="card"><h1>Wycofaj błędną listę pakową</h1>
          {% if message %}<p role="status">{{ message }}</p>{% if code == 200 %}<p><a class="btn primary" href="{{ url_for('order_packing_list_download_admin',order_id=order_id) }}">Przygotuj poprawną listę</a></p>{% endif %}{% endif %}
          {% if info %}<p>{{ info['package']['customer']['name'] }} · {{ info['package']['total_qty'] }} szt.</p>
          <p>Lista przestanie być podstawą nowej faktury. Jej PDF i pozycje pozostaną w historii.
          Wycofanie nie wysyła e-maila i nie zmienia ilości na magazynie.</p>
          {% if not info['package']['invoice_id'] %}<form method="post"><button class="btn danger" type="submit">Wycofaj tę listę</button></form>
          {% else %}<p>Ta lista jest już powiązana z fakturą i nie może zostać wycofana.</p>{% endif %}{% endif %}
          <p><a class="btn" href="{{ url_for('order_view',order_id=order_id) }}">Wróć do zamówienia</a></p></div>
          {% endblock %}""", message=message, info=info, order_id=order_id, code=code), code

    @app.get("/orders/<int:order_id>")
    def order_view(order_id):
        maybe_pull_shared_from_supabase()
        c = conn()
        cur = c.cursor()
        cur.execute("SELECT * FROM orders WHERE id=?", (order_id,))
        o = cur.fetchone()
        if not o:
            c.close()
            abort(404)

        import inpost_tracking
        shipment_status_error = ""
        # Rebuild only the cache before diagnostics. This does not poll InPost,
        # finalize a shipment or send mail on an ordinary page view.
        c.close()

        architect_promo = None
        if supabase_enabled():
            try:
                redemption = architect_order_redemption(order_id)
                if redemption:
                    codes = supabase_request('/rest/v1/architect_codes',params={
                        'select':'code,architect_id,status',
                        'id':f"eq.{redemption['code_id']}",'limit':1},timeout=10) or []
                    architect = supabase_request('/rest/v1/architect_profiles',params={
                        'select':'first_name,last_name,studio_name',
                        'id':f"eq.{codes[0]['architect_id']}",'limit':1},timeout=10) or [] if codes else []
                    lines = supabase_request('/rest/v1/architect_sale_lines',params={
                        'select':'wholesale_net_before,manufacturer_discount_net,wholesale_net_after',
                        'redemption_id':f"eq.{redemption['id']}",'limit':100},timeout=10) or []
                    architect_promo = {
                        'code':codes[0]['code'] if codes else '',
                        'code_status':codes[0]['status'] if codes else '',
                        'architect_name':(' '.join(filter(None,[architect[0].get('first_name'),architect[0].get('last_name')])) if architect else ''),
                        'studio_name':architect[0].get('studio_name') if architect else '',
                        'distributor_id':redemption['distributor_id'],
                        'standard_net':sum(Decimal(str(x['wholesale_net_before'])) for x in lines),
                        'discount_net':sum(Decimal(str(x['manufacturer_discount_net'])) for x in lines),
                        'final_net':sum(Decimal(str(x['wholesale_net_after'])) for x in lines),
                    }
            except Exception:
                app.logger.exception('Nie udało się pobrać danych rabatu architekta dla zamówienia %s',order_id)
        try:
            inpost_tracking.restore_packing_scope(sys.modules[app.import_name], dict(o))
            if not norm(o['inpost_shipment_id']):
                # Manually shipped parcels have no InPost provider ID. Their
                # durable packing evidence must also survive a cold Render cache.
                import reconciliation_store
                reconciliation_store.restore(sys.modules[app.import_name], order_id)
        except Exception as exc:
            shipment_status_error = str(exc)
        c = conn()
        cur = c.cursor()
        refresh_result = None
        if request.args.get("refresh_shipment") == "1" and norm(o["inpost_shipment_id"]):
            refresh_result = inpost_tracking.process(sys.modules[app.import_name], dict(o), source='manual')
            if not refresh_result.get('ok'):
                if refresh_result.get('stage') == 'sync' and refresh_result.get('orders_applied'):
                    shipment_status_error = 'Zamówienia zapisano lokalnie; synchronizacja Supabase czeka na ponowienie.'
                elif refresh_result.get('stage') == 'notification' and refresh_result.get('orders_applied'):
                    shipment_status_error = ('Zamówienia zapisano; powiadomienie klienta: ' +
                                             inpost_tracking.notification_label(refresh_result.get('notification_state')) + '.')
                elif refresh_result.get('stage') == 'api':
                    shipment_status_error = 'Nie udało się pobrać statusu z InPost: ' + norm(refresh_result.get('error'))[:180]
                else:
                    shipment_status_error = norm(refresh_result.get('error')) or 'Nie udało się zastosować statusu przesyłki.'
            cur.execute("SELECT * FROM orders WHERE id=?", (order_id,))
            o = cur.fetchone()
        shipment_state = inpost_tracking.read(c, norm(o['inpost_shipment_id'])) if o['inpost_shipment_id'] else None
        import inpost_reconciliation
        shipment_work = inpost_reconciliation.read(c, norm(o['inpost_shipment_id'])) if o['inpost_shipment_id'] else None
        shipment_status = shipment_state['status_code'] if shipment_state else ''
        if shipment_state and shipment_state['last_result'] in {'api_error','apply_error','applied_with_error','stale_shipment','scope_conflict'}:
            shipment_status_error = shipment_status_error or shipment_state['last_error']
        notice = inpost_tracking.notification_view(c, norm(o['inpost_shipment_id'])) if o['inpost_shipment_id'] else None
        notice_state = notice['state'] if notice else ('pending' if o['inpost_shipment_id'] else 'not_prepared')
        if shipment_state and shipment_state['last_result'] == 'applied_with_error' and not refresh_result:
            shipment_status_error = ('Zamówienia zapisano; synchronizacja Supabase czeka na ponowienie.'
                                     if shipment_state['sync_state'] == 'pending' else
                                     'Zamówienia zapisano; powiadomienie klienta: ' +
                                     inpost_tracking.notification_label(notice_state) + '.')
        shipment_scope = inpost_tracking.scope_diagnostic(c, dict(o)) if o['inpost_shipment_id'] else None

        cur.execute("""
          SELECT oi.*, p.model, p.ean, p.name,
                 COALESCE(s.qty, 0) AS stock_qty,
                 MAX(0, oi.qty - COALESCE((
                    SELECT SUM(ia.qty)
                    FROM invoice_allocations ia
                    WHERE ia.order_item_id=oi.id
                 ), 0)) AS remaining_qty,
                 COALESCE(oi.unit_net_price, pr.net_price, 0) AS net_price,
                 COALESCE(oi.unit_gross_price, pr.gross_price, 0) AS gross_price,
                 COALESCE(oi.currency, ord.currency, 'PLN') AS currency,
                 (oi.qty * COALESCE(oi.unit_net_price, pr.net_price, 0)) AS line_value_net,
                 (oi.qty * COALESCE(oi.unit_gross_price, pr.gross_price, 0)) AS line_value_gross,
                 COALESCE(s.qty,0) AS stock,
                 COALESCE((
                    SELECT SUM(ci.qty)
                    FROM china_items ci
                    JOIN china_packages cp ON cp.id=ci.package_id
                    WHERE ci.product_id=oi.product_id
                      AND cp.status IN ('ordered', 'shipped', 'problem')
                 ), 0) AS in_delivery
          FROM order_items oi
          JOIN orders ord ON ord.id=oi.order_id
          JOIN products p ON p.id=oi.product_id
          LEFT JOIN stock s ON s.product_id=p.id
          LEFT JOIN pricing pr ON (TRIM(LOWER(pr.model)) = TRIM(LOWER(p.model)) OR TRIM(LOWER(pr.model)) = TRIM(LOWER(p.sku)))
          WHERE oi.order_id=?
          ORDER BY oi.id
        """, (order_id,))
        items = [dict(r) for r in cur.fetchall()]

        for it in items:
            # Match the invoice engine: VAT is rounded on the complete net line.
            # Multiplying a rounded unit gross can differ by a cent for qty > 1.
            line_net = money_dec(it.get("line_value_net"))
            it["line_value_gross"] = money_float(
                line_net if (it.get("currency") or o["currency"] or "PLN") == "EUR"
                else line_net + vat23_from_net(line_net)
            )
            it["in_delivery_available"] = int(it.get("in_delivery", 0))
            it["delivery_used"] = 0
            it["line_shortage"] = 0

        if items and norm(o["status"]).lower() in CURRENT_ORDER_STATUSES:
            product_ids = sorted({int(item["product_id"]) for item in items})
            product_ph = ",".join("?" for _ in product_ids)
            status_ph = ",".join("?" for _ in CURRENT_ORDER_STATUSES)
            cur.execute(f"""
              SELECT oi.product_id,
                     SUM(MAX(0, oi.qty - COALESCE((
                       SELECT SUM(ia.qty) FROM invoice_allocations ia
                       WHERE ia.order_item_id=oi.id
                     ),0))) AS remaining_qty
              FROM order_items oi
              JOIN orders earlier ON earlier.id=oi.order_id
              WHERE earlier.id < ?
                AND COALESCE(earlier.warehouse_issued,0)=0
                AND LOWER(COALESCE(earlier.status,'')) IN ({status_ph})
                AND oi.product_id IN ({product_ph})
              GROUP BY oi.product_id
            """, (order_id, *sorted(CURRENT_ORDER_STATUSES), *product_ids))
            prior_demand = {
                int(row["product_id"]): int(row["remaining_qty"] or 0)
                for row in cur.fetchall()
            }
            pool_available = {}
            pool_delivery = {}
            for item in items:
                product_id = int(item["product_id"])
                if product_id in pool_available:
                    continue
                stock_qty = max(0, int(item.get("stock_qty") or 0))
                incoming_qty = max(0, int(item.get("in_delivery") or 0))
                earlier_need = prior_demand.get(product_id, 0)
                pool_available[product_id] = max(0, stock_qty - earlier_need)
                pool_delivery[product_id] = max(
                    0, incoming_qty - max(0, earlier_need - stock_qty)
                )
            for it in items:
                product_id = int(it["product_id"])
                need = int(it.get("remaining_qty") or 0)
                available_now = pool_available.get(product_id, 0)
                from_stock = min(available_now, need)
                pool_available[product_id] = available_now - from_stock
                need_after_stock = need - from_stock

                delivery_now = pool_delivery.get(product_id, 0)
                from_delivery = min(delivery_now, need_after_stock)
                pool_delivery[product_id] = delivery_now - from_delivery
                it.update({
                    "in_delivery_available": from_delivery,
                    "delivery_used": from_delivery,
                    "line_shortage": need_after_stock - from_delivery,
                })

        cur.execute("SELECT id, sku, model, name FROM products WHERE COALESCE(archived,0)=0 ORDER BY sku LIMIT 5000")
        products_rows = cur.fetchall()
        cur.execute("""
          SELECT i.*, COALESCE(m.sent_to_client,0) AS sent_to_client,
                 COALESCE(k.status,'') AS ksef_status,
                 COALESCE(k.ksef_number,'') AS ksef_number
          FROM invoices i
          LEFT JOIN invoice_meta m ON m.invoice_id=i.id
          LEFT JOIN ksef_documents k ON k.invoice_id=i.id
          WHERE i.order_id=? OR EXISTS(SELECT 1 FROM invoice_allocations ia WHERE ia.invoice_id=i.id AND ia.order_id=?)
          ORDER BY i.id DESC
          LIMIT 1
        """, (order_id,order_id))
        invoice_row = cur.fetchone()
        c.close()

        order_url = build_public_url(url_for("order_view", order_id=order_id))
        open_selection = load_open_packing_selection(order_id)
        import packing_versions
        packing_db = conn()
        try:
            current_package = packing_versions.current_for_order(packing_db, order_id)
            shipment_form_version = packing_versions.shipment_form_version(packing_db, current_package)
            saved_packing_documents = packing_versions.saved_documents_for_order(packing_db, order_id)
            current_document = next((doc for doc in saved_packing_documents if current_package
                and doc['batch_id'] == current_package['batch_id']), None)
            packing_history_documents = [doc for doc in saved_packing_documents if doc is not current_document]
            can_edit_packing = False
            if current_document and not current_document['invoice_id'] and not current_document['shipped']:
                import packing_correction, invoice_jobs
                try:
                    packing_correction._assert_no_current_shipping(packing_db, current_package)
                    can_edit_packing = not invoice_jobs.pending_for_orders(sys.modules[app.import_name], current_package['order_ids'])
                except packing_correction.CorrectionConflict:
                    pass
        finally:
            packing_db.close()
        pending_package = bool(current_package and not current_package.get('shipment_confirmed'))
        resume_url = (url_for('order_invoice', order_id=order_id, from_packing='1') if open_selection
                      else url_for('order_packing_list_download_admin', order_id=order_id, after_invoice='1') if pending_package
                      else url_for('order_packing_list_download_admin', order_id=order_id))

        tpl = r"""
        {% extends "base.html" %}
        {% block content %}
          <style>
            .order-shell{max-width:1240px;margin:0 auto}.order-head{padding:22px 24px}.order-headline{display:flex;align-items:flex-start;gap:12px;flex-wrap:wrap}.order-headline h1{font-size:30px;margin:0}.order-kicker{color:#5577ee;font-size:12px;font-weight:750;margin-bottom:5px}.order-created{margin-top:5px}.order-primary{margin-left:auto}
            .order-progress{display:grid;grid-template-columns:repeat(5,1fr);padding:22px 26px 18px;overflow:visible}.progress-step{position:relative;text-align:center;color:#7b879d;font-size:11px;font-weight:650}.progress-step:before{content:"";position:absolute;left:-50%;right:50%;top:12px;height:2px;background:#dfe5f0}.progress-step:first-child:before{display:none}.progress-dot{position:relative;z-index:1;display:grid;place-items:center;width:25px;height:25px;margin:0 auto 8px;border-radius:50%;background:#eef1f6;color:#76839a;border:1px solid #dce2ec;font-size:11px}.progress-step.done:before,.progress-step.active:before{background:#32b37f}.progress-step.done .progress-dot{background:#28ad77;border-color:#28ad77;color:#fff}.progress-step.active .progress-dot{background:#5577ee;border-color:#5577ee;color:#fff;box-shadow:0 0 0 5px rgba(85,119,238,.12)}.progress-step.done,.progress-step.active{color:#253553}.progress-label{display:block;font-size:12px}.progress-current{display:block;margin-top:2px;font-size:10px;color:#5577ee}
            .order-work{display:grid;grid-template-columns:minmax(0,1.35fr) minmax(280px,.65fr);gap:16px}.panel-title{display:flex;align-items:center;gap:10px;margin-bottom:14px}.panel-icon{display:grid;place-items:center;width:34px;height:34px;border-radius:11px;background:#edf3ff;color:#4569de;font-size:17px}.panel-title h2{margin:0}.order-actions{display:flex;gap:9px;flex-wrap:wrap}.shipment-grid{display:grid;grid-template-columns:145px 1fr;gap:9px 12px;font-size:13px}.shipment-grid .muted{font-size:12px}.status-line{display:inline-flex;align-items:center;gap:7px;color:#16835f;font-weight:700}.status-line:before{content:"";width:8px;height:8px;border-radius:50%;background:#28ad77}.doc-list{display:grid;gap:9px}.doc-row{display:flex;align-items:center;gap:10px;padding:10px 11px;border:1px solid #e8ecf3;border-radius:13px;background:#fbfcff}.doc-mark{display:grid;place-items:center;width:30px;height:30px;border-radius:9px;background:#edf3ff;color:#4569de}.doc-row .btn{margin-left:auto;padding:7px 10px;font-size:11px}.order-bottom{display:grid;grid-template-columns:1fr 1fr;gap:16px}.order-bottom .card{margin-bottom:16px}.compact-note{padding:11px 13px}.more-options summary{list-style:none;cursor:pointer}.more-options summary::-webkit-details-marker{display:none}.more-options[open] summary{margin-bottom:14px}.manual-panel{padding-top:14px;border-top:1px solid #edf0f5}.manual-panel form{margin-top:10px}.danger-zone{margin-top:14px;padding-top:14px;border-top:1px solid #f2dce0}
            @media(max-width:900px){.order-work,.order-bottom{grid-template-columns:1fr}.order-progress{padding-left:8px;padding-right:8px}.progress-label{font-size:10px}.order-primary{margin-left:0;width:100%}.order-primary .btn{width:100%}}
            @media(max-width:560px){.order-progress{grid-template-columns:1fr;gap:8px;padding:16px}.progress-step{display:grid;grid-template-columns:28px 1fr;text-align:left;align-items:center}.progress-step:before{left:12px;right:auto;top:-10px;width:2px;height:18px}.progress-dot{margin:0}.progress-current{grid-column:2}.shipment-grid{grid-template-columns:1fr}.order-headline h1{font-size:25px}}
          </style>
          {% set status=(o['status'] or '')|lower %}
          {% set initial=status in ['new','pending','unconfirmed'] %}
          {% set confirmed=status == 'confirmed' %}
          {% set packing=status in ['packed','packed_partial','in_delivery','issued'] %}
          {% set shipping=status in ['shipped','partially_shipped'] %}
          {% set finished=status == 'completed' %}
          <div class="order-shell">
          {% if status == 'cancelled' %}<div class="card" role="status"><h2>Zamówienie anulowane</h2><p>Pozycje i dokumenty pozostają w historii. Tego zamówienia nie należy ponownie realizować.</p>{% if architect_promo %}<a class="btn" href="{{ url_for('architect_order_cancel',order_id=o['id']) }}">Sprawdź zwolnienie kodu</a>{% endif %}</div>{% endif %}
          <div class="card order-head">
            <div class="order-headline">
              <div>
                <div class="order-kicker">← <a href="{{ url_for('orders') }}">Powrót do listy zamówień</a></div>
                <h1>{{ order_display_no(o['id'], o['created_at'], o['order_no'], o['note']) }}</h1>
                <div class="muted order-created">Utworzono: {{ o['created_at'] }} · Kod do skanowania: {{ canonical_order_no(o['id'], o['created_at'], o['order_no']) }}</div>
              </div>
              <span class="badge {{ order_status_css(o['status']) }}">{{ order_status_label(o['status']) }}</span>
              <div class="order-primary">
                {% if pending_package %}<a class="btn primary" href="{{ resume_url }}">{% if open_selection %}Faktura z zapisanej listy →{% else %}Dokończ nadanie →{% endif %}</a>
                {% elif finished %}<span class="btn ok">Zamówienie zrealizowane</span>
                {% elif o['inpost_shipment_id'] %}<a class="btn primary" href="{{ url_for('order_inpost_label', order_id=o['id'], bundle='1') }}">Pobierz etykietę</a>
                {% else %}<a class="btn primary" href="{{ resume_url }}">{% if open_selection %}Faktura z zapisanej listy →{% else %}Kontynuuj realizację →{% endif %}</a>{% endif %}
              </div>
            </div>
          </div>

          {% if architect_promo %}<div class="card" style="border-color:#c9b78f;background:#fbf8f1">
            <h2>Rabat architekta</h2>
            {% if status != 'cancelled' %}<p><a class="btn danger" href="{{ url_for('architect_order_cancel',order_id=o['id']) }}">Anuluj zamówienie i zwolnij kod</a></p>{% endif %}
            <div class="grid3"><div><small>Kod</small><br><b>{{ architect_promo.code }}</b><br><small>Status: {{ architect_promo.code_status }}</small></div>
              <div><small>Architekt</small><br><b>{{ architect_promo.architect_name }}</b><br>{{ architect_promo.studio_name }}</div>
              <div><small>Dystrybutor ID</small><br><b>{{ architect_promo.distributor_id }}</b></div></div>
            <p>Wartość standardowa netto: <b>{{ '%.2f'|format(architect_promo.standard_net) }} PLN</b> · rabat Niedźwieccy: <b>{{ '%.2f'|format(architect_promo.discount_net) }} PLN</b> · wartość po rabacie: <b>{{ '%.2f'|format(architect_promo.final_net) }} PLN</b></p>
          </div>{% endif %}

          <div class="card order-progress">
            <div class="progress-step {% if not initial %}done{% else %}active{% endif %}"><span class="progress-dot">{% if not initial %}✓{% else %}1{% endif %}</span><span class="progress-label">Niepotwierdzone</span>{% if initial %}<span class="progress-current">Aktualny status</span>{% endif %}</div>
            <div class="progress-step {% if packing or shipping or finished %}done{% elif confirmed %}active{% endif %}"><span class="progress-dot">{% if packing or shipping or finished %}✓{% else %}2{% endif %}</span><span class="progress-label">Potwierdzone</span>{% if confirmed %}<span class="progress-current">Aktualny status</span>{% endif %}</div>
            <div class="progress-step {% if shipping or finished %}done{% elif packing %}active{% endif %}"><span class="progress-dot">{% if shipping or finished %}✓{% else %}3{% endif %}</span><span class="progress-label">{% if status == 'packed_partial' %}Pakowanie częściowej wysyłki{% elif status == 'in_delivery' %}W dostawie{% elif status == 'issued' %}W realizacji{% else %}W trakcie pakowania / czeka na kuriera{% endif %}</span>{% if packing %}<span class="progress-current">Aktualny status</span>{% endif %}</div>
            <div class="progress-step {% if finished %}done{% elif shipping %}active{% endif %}"><span class="progress-dot">{% if finished %}✓{% else %}4{% endif %}</span><span class="progress-label">{% if status == 'partially_shipped' %}Wysłane częściowo{% else %}Wysłane{% endif %}</span>{% if shipping %}<span class="progress-current">Aktualny status</span>{% endif %}</div>
            <div class="progress-step {% if finished %}active{% endif %}"><span class="progress-dot">5</span><span class="progress-label">Zrealizowane</span>{% if finished %}<span class="progress-current">Aktualny status</span>{% endif %}</div>
          </div>

          <div class="order-work">
            <div class="card">
              <div class="panel-title"><span class="panel-icon">▣</span><div><h2>Realizacja zamówienia</h2><div class="muted">{{ order_status_label(o['status']) }}</div></div></div>
              <div class="order-actions">
                {% if open_selection or not finished %}<a class="btn primary" href="{{ resume_url }}">{% if open_selection %}Faktura z zapisanej listy →{% else %}Kontynuuj realizację →{% endif %}</a>{% endif %}
                <a class="btn" href="{{ url_for('order_view', order_id=o['id'], manual_shipment='1') }}#manual-shipment">Wpisz numer nadanej przesyłki</a>
                {% if o['tracking_no'] %}<a class="btn" target="_blank" href="{{ carrier_tracking_url(o['carrier'], o['tracking_no']) }}">Śledź przesyłkę</a>{% endif %}
                {% if o['inpost_shipment_id'] %}<a class="btn" href="{{ url_for('order_inpost_label', order_id=o['id'], bundle='1') }}">PDF A4 + A6</a>{% endif %}
              </div>
              <div class="line"></div>
              <div class="shipment-grid">
                <span class="muted">Kurier</span><b>{{ o['carrier'] or 'Jeszcze niewybrany' }}</b>
                <span class="muted">Numer przesyłki</span><span>{{ o['tracking_no'] or 'Jeszcze nie nadano' }}</span>
                <span class="muted">Status zamówienia</span><span class="status-line">{{ order_status_label(o['status']) }}</span>
                {% if o['inpost_shipment_id'] %}<span class="muted">Status przesyłki InPost</span><span>{% if shipment_status %}<b>{{ inpost_status_label(shipment_status) }}</b> <small class="muted">({{ shipment_status }})</small>{% else %}<span class="muted">Jeszcze nieodświeżony</span>{% endif %}{% if shipment_state and shipment_state['verified_at'] %}<br><small>Zweryfikowano: {{ shipment_state['verified_at'] }}{% if shipment_state['status_event_at'] %}; zdarzenie: {{ shipment_state['status_event_at'] }}{% endif %}</small>{% endif %}{% if shipment_state and shipment_state['last_attempt_at'] %}<br><small>Ostatnia próba: {{ shipment_state['last_attempt_at'] }}; wynik: {{ inpost_result_label(shipment_state['last_result']) }}</small>{% endif %}{% if refresh_result and refresh_result.get('result') == 'unchanged' %}<br><small>Odczyt udany, bez zmiany statusu.</small>{% elif refresh_result and refresh_result.get('result') == 'recent' %}<br><small>Sprawdzono niedawno; kolejne ręczne pobranie możliwe po 30 sekundach.</small>{% elif refresh_result and refresh_result.get('result') == 'busy' %}<br><small>Sprawdzanie tej przesyłki już trwa.</small>{% endif %}{% if shipment_state and shipment_state['sync_state'] in ('pending','conflict') %}<br><span style="color:#b92d43;">Synchronizacja Supabase: {{ shipment_state['sync_state'] }}. {{ shipment_state['sync_error'] }}</span>{% endif %}{% if shipment_status_error %}<br><span style="color:#b92d43;">{{ shipment_status_error }}</span>{% endif %} <a class="btn" style="padding:5px 9px;font-size:11px;margin-left:7px;" href="{{ url_for('order_view', order_id=o['id'], refresh_shipment='1') }}">Odśwież status</a></span>{% endif %}
                {% if shipment_work %}<span class="muted">Zastosowanie statusu</span><span>{% if shipment_work['apply_state'] == 'applied' %}Zamówienia zapisano lokalnie ({{ shipment_work['applied_at'] }}).{% else %}Oczekuje na lokalne uzgodnienie; automat ponowi próbę.{% endif %}{% if shipment_work['receipt_error'] %}<br><span style="color:#b92d43;">{{ shipment_work['receipt_error'] }}</span>{% endif %}</span>{% endif %}
                {% if shipment_state and shipment_state['verified_at'] and not shipment_state['status_event_at'] %}<span class="muted">Czas zdarzenia</span><span>Brak potwierdzonego czasu zdarzenia w dostępnej historii InPost.</span>{% endif %}
                <span class="muted">Powiadomienie klienta</span><span>{{ inpost_notification_label(notice_state) }}{% if notice and notice['result_text'] %}<br><small>{{ notice['result_text'] }}</small>{% endif %}</span>
                {% if shipment_scope and (shipment_scope['error'] or shipment_scope['missing_shipment_id'] or shipment_scope['outside_packing_list'] or shipment_scope['tracking_conflict_ids']) %}<span class="muted">Zakres paczki</span><span style="color:#b92d43;">Wymaga sprawdzenia. Lista pakowa: {{ shipment_scope['packing_order_ids'] }}; bieżąca przesyłka: {{ shipment_scope['order_ids'] }}; brak ID: {{ shipment_scope['missing_shipment_id'] }}; poza listą: {{ shipment_scope['outside_packing_list'] }}; sprzeczny tracking: {{ shipment_scope['tracking_conflict_ids'] }}. {{ shipment_scope['error'] }}</span>{% endif %}
              </div>
            </div>
            <div class="card">
              <div class="panel-title"><span class="panel-icon">▤</span><h2>Dokumenty</h2></div>
              {% if shipment_status_error and not o['inpost_shipment_id'] %}<p class="hint">Nie udało się odczytać aktualnej listy pakowej. Odśwież stronę po przywróceniu połączenia.</p>{% endif %}
              <div class="doc-list">
                {% if invoice %}<div class="doc-row"><span class="doc-mark">F</span><div><b>Faktura</b><div class="muted">{{ invoice['invoice_no'] }}{% if invoice['publication_state'] != 'complete' %} · zapis niedokończony{% endif %}</div></div>{% if invoice['publication_state'] == 'complete' %}<a class="btn" href="{{ url_for('invoice_download_admin', invoice_id=invoice['id']) }}" target="_blank">Pobierz</a>{% else %}<a class="btn" href="{{ url_for('order_invoice', order_id=o['id']) }}">Dokończ zapis</a>{% endif %}</div>{% else %}<div class="doc-row"><span class="doc-mark">F</span><div><b>Faktura</b><div class="muted">Jeszcze niewystawiona</div></div></div>{% endif %}
                {% if current_document %}{% set doc=current_document %}
                <div class="doc-row" data-current-packing><span class="doc-mark">L</span><div style="min-width:0"><b>Lista pakowa{% if doc['shipped'] %} · wysłana{% endif %}</b><div class="muted">{{ doc['created_at'] }}<br>{{ doc['total_qty'] }} szt. · {{ doc['order_count'] }} zamówień</div></div><a class="btn" href="{{ url_for('order_saved_packing_document' if doc['shipped'] else 'order_packing_current_print', order_id=o['id'], file_hash=doc['file_hash']) }}" target="_blank">Pobierz PDF</a></div>
                {% if not doc['shipped'] %}<div class="order-actions">
                  {% if can_edit_packing %}<a class="btn" href="{{ url_for('order_packing_list_download_admin',order_id=o['id']) }}">Zmień ilości</a>{% endif %}
                  <details class="packing-actions"><summary class="btn" aria-label="Opcje listy pakowej">⋯</summary><div class="doc-list" style="margin-top:8px">
                    <a class="btn" style="white-space:normal" href="{{ url_for('order_packing_correction',order_id=o['id'],file_hash=doc['file_hash']) }}">Wyślij poprawioną listę klientowi</a>
                    {% if can_edit_packing %}<a class="btn" href="{{ url_for('order_packing_withdraw',order_id=o['id'],file_hash=doc['file_hash']) }}">Wycofaj listę</a>{% endif %}
                  </div></details>
                </div>{% endif %}{% endif %}
                {% if packing_history_documents %}<details class="packing-history"><summary style="cursor:pointer;padding:10px 0">Historia list ({{ packing_history_documents|length }})</summary><div class="doc-list">
                  {% for doc in packing_history_documents %}<div class="doc-row"><div style="min-width:0"><b>{% if doc['shipped'] %}Wysłana{% elif doc['withdrawn'] %}Wycofana{% else %}Wcześniejsza wersja{% endif %}</b><div class="muted">{{ doc['created_at'] }}<br>{{ doc['total_qty'] }} szt. · {{ doc['order_count'] }} zamówień</div></div><a class="btn" href="{{ url_for('order_saved_packing_document',order_id=o['id'],file_hash=doc['file_hash']) }}" target="_blank">PDF</a></div>{% endfor %}
                </div></details>{% endif %}
                {% if not saved_packing_documents and invoice and invoice['publication_state'] == 'complete' %}<div class="doc-row"><span class="doc-mark">L</span><div><b>Lista pakowa</b><div class="muted">Do faktury {{ invoice['invoice_no'] }}</div></div><a class="btn" href="{{ url_for('invoice_packing_list_download_admin', invoice_id=invoice['id']) }}" target="_blank">Pobierz</a></div>{% endif %}
                {% if o['inpost_shipment_id'] %}<div class="doc-row"><span class="doc-mark">E</span><div><b>Etykieta kurierska</b><div class="muted">{{ o['carrier'] or 'InPost' }}</div></div><a class="btn" href="{{ url_for('order_inpost_label', order_id=o['id']) }}">Pobierz</a></div>{% endif %}
              </div>
            </div>
          </div>

          <div class="order-bottom">
            <div class="card">
              <div class="panel-title"><span class="panel-icon">♙</span><h2>Zamawiający</h2></div>
              <div><b>{{ o['customer_name'] }}</b></div><div class="muted" style="white-space:pre-line;margin-top:6px;">{{ o['customer_address'] or '-' }}</div>
              <div class="muted" style="margin-top:8px;">Tel: {{ o['customer_phone'] or '-' }} · Email: {{ o['customer_email'] or '-' }}</div>
            </div>
            <div class="card">
              <div class="panel-title"><span class="panel-icon">✎</span><h2>Notatka</h2></div>
              <div>{{ o['note'] or '-' }}</div>
              <div class="hint compact-note" style="margin-top:12px;">Stan magazynowy jest rozliczany przez istniejący proces faktury. Status zamówienia zmienia się zgodnie z jego aktualnym etapem.</div>
            </div>
          </div>

          <details class="card more-options" {% if request.args.get('manual_shipment') == '1' %}open{% endif %}>
            <summary class="btn">Więcej opcji ▾</summary>
            <div class="manual-panel">
            <div class="flex">
              <form method="post" action="{{ url_for('order_status_update', order_id=o['id']) }}" class="flex" style="margin-left:10px;">
                <select name="status" aria-label="Ręczna korekta statusu">
                  {% for status_key in ['new','confirmed','packed','packed_partial','in_delivery','shipped','partially_shipped','issued','completed','cancelled'] %}
                    <option value="{{ status_key }}" {% if (o['status'] or '')|lower == status_key %}selected{% endif %}>{{ order_status_label(status_key) }}</option>
                  {% endfor %}
                </select>
                <button class="btn" type="submit" onclick="return confirm('Zapisać ręczną korektę statusu? Nie zmieni to stanu magazynowego ani nie wyśle e-maila.')">Zmień status</button>
              </form>
              <div class="right flex">
                <a class="btn primary" href="{{ url_for('order_packing_list_download_admin', order_id=o['id']) }}">Pakuj</a>
                {% if (o['currency'] or 'PLN') == 'EUR' %}
                  <form method="post" action="{{ url_for('order_proforma', order_id=o['id']) }}" target="_blank" class="flex">
                    <label class="muted small">Wysyłka EUR
                      <input type="number" name="shipping_cost_eur" min="0" max="999999.99" step="0.01" value="{{ '%.2f'|format(o['shipping_cost_eur'] or 0) }}" required style="width:110px;">
                    </label>
                    <button class="btn primary" type="submit">Zapisz i pobierz proformę EUR</button>
                  </form>
                  <a class="btn primary" href="{{ url_for('order_invoice', order_id=o['id']) }}">Faktura WDT 0%</a>
                {% else %}
                  <a class="btn primary" href="{{ url_for('order_invoice', order_id=o['id']) }}">Faktura</a>
                {% endif %}
                <form method="post" action="{{ url_for('order_confirmation_resend', order_id=o['id']) }}">
                  <button class="btn" type="submit">Wyślij ponownie potwierdzenie</button>
                </form>
                  <a class="btn primary" href="{{ url_for('order_label', order_id=o['id']) }}">Etykieta 30x50</a>
                  {% if locked %}
                    <span class="badge">Wydane z magazynu</span>
                  {% endif %}
                  <form method="post" action="{{ url_for('order_delete', order_id=o['id']) }}" onsubmit="return confirm('UsunÄ…Ä‡ zamĂłwienie?')">
                    <button class="btn danger" type="submit">UsuĹ„ zamĂłwienie</button>
                  </form>
              </div>
            </div>
            <form id="manual-shipment" method="post" action="{{ url_for('order_mark_shipped', order_id=o['id']) }}" class="flex" style="margin-top:14px;padding:14px;border:1px solid #dbe4f2;border-radius:16px;background:#f8fbff;">
              <input type="hidden" name="shipment_form_version" value="{{ shipment_form_version }}">
              <div><b>Numer przesyłki dla aktualnej listy</b><div class="muted">{% if current_package %}Lista z {{ current_package['created_at'] }} · {{ current_package['total_qty'] }} szt.{% else %}Najpierw zapisz listę pakową.{% endif %}</div>{% if pending_package and o['tracking_no'] %}<div class="muted">Poprzednia przesyłka: {{ o['tracking_no'] }}</div>{% endif %}</div>
              {% if o['inpost_shipment_id'] %}
                <a class="btn primary" href="{{ url_for('order_inpost_label', order_id=o['id'], bundle='1') }}">Pobierz PDF A4 + A6</a>
              {% else %}
                <a class="btn" href="{{ url_for('order_inpost_create', order_id=o['id']) }}">Generuj etykietę InPost</a>
              {% endif %}
              <select name="carrier" required style="min-width:150px;">
                <option value="">-- Kurier --</option>
                {% for carrier_key, carrier_name in [('inpost','InPost'),('dpd','DPD'),('fedex','FedEx'),('dhl','DHL'),('ups','UPS')] %}
                  <option value="{{ carrier_key }}" {% if (o['carrier'] or '')|lower == carrier_key %}selected{% endif %}>{{ carrier_name }}</option>
                {% endfor %}
              </select>
              <input name="tracking_no" value="{{ '' if pending_package else (o['tracking_no'] or '') }}" placeholder="Numer aktualnej przesyłki" required style="min-width:260px;">
              <div class="muted" style="flex-basis:100%;">Po regeneracji faktury możesz wpisać numer tej samej paczki, jeśli zawiera pozycje aktualnej listy i jedzie do tego samego odbiorcy.</div>
              <label style="display:flex;align-items:center;gap:7px;"><input type="checkbox" name="notify_customer" value="1"> Wyślij e-mail klientowi</label>
              <button class="btn primary" type="submit" {% if not current_package %}disabled{% endif %}>Zapisz numer przesyłki</button>
              {% if o['tracking_no'] %}<a class="btn" target="_blank" href="{{ carrier_tracking_url(o['carrier'], o['tracking_no']) }}">Śledź</a>{% endif %}
            </form>
            {% if request.args.get('shipment_rebound') == '1' %}<div class="hint" style="margin-top:10px;">Numer przesyłki połączono z aktualną listą i fakturą. Poprzednia lista pozostała w historii. E-mail nie został wysłany ponownie.</div>
            {% elif request.args.get('shipment_sent') == '1' %}<div class="hint" style="margin-top:10px;">Status i numer przesyłki zapisane.{% if request.args.get('notification_skipped') == '1' %} Powiadomienie klienta zostało pominięte.{% else %} Klient otrzymał e-mail.{% endif %}</div>{% endif %}
            {% if request.args.get('shipment_email_error') %}<div class="hint" style="margin-top:10px;">Status zapisany, ale e-mail nie został wysłany: {{ request.args.get('shipment_email_error') }}</div>{% endif %}
            {% if request.args.get('confirmation_sent') == '1' %}
              <div class="hint" style="margin-top:10px;">Potwierdzenie zamówienia zostało wysłane ponownie.</div>
            {% elif request.args.get('confirmation_error') %}
              <div class="hint" style="margin-top:10px; border-color:#fecaca; background:#fff1f2;">Nie udało się wysłać potwierdzenia: {{ request.args.get('confirmation_error') }}</div>
            {% endif %}
            </div>
          </details>

          {% if not locked %}
          <div class="card">
            <h2>Dodaj produkt do zamĂłwienia</h2>
            <form method="post" action="{{ url_for('order_item_add', order_id=o['id']) }}" class="items-row">
              <div>
                <select name="product_id" required>
                  <option value="">-- wybierz produkt --</option>
                  {% for p in products %}
                    <option value="{{ p['id'] }}">{{ p['sku'] }}{% if p['model'] %} â€˘ {{ p['model'] }}{% endif %}{% if p['name'] %} â€˘ {{ p['name'] }}{% endif %}</option>
                  {% endfor %}
                </select>
              </div>
              <div>
                <input name="qty" value="1" required>
              </div>
              <div class="flex" style="align-items:flex-end;">
                <button class="btn primary" type="submit">Dodaj</button>
              </div>
            </form>
          </div>
          {% endif %}

          <div class="card">
            <h2>Pozycje</h2>
            <table>
              <thead>
                <tr><th>SKU</th><th>Model / Nazwa</th><th>Zamówiono</th><th>Cena netto</th><th>Cena brutto</th><th>WartoĹ›Ä‡ netto</th><th>WartoĹ›Ä‡ brutto</th><th>Stan teraz</th><th>W dostawie (dostÄ™pne)</th><th>Realizacja</th><th>Akcje</th></tr>
              </thead>
              <tbody>
                {% set ns = namespace(total_net=0, total_gross=0) %}
                {% for it in items %}
                  {% set ns.total_net = ns.total_net + it['line_value_net'] %}
                  {% set ns.total_gross = ns.total_gross + it['line_value_gross'] %}
                  <tr>
                    <td><b>{{ it['sku'] }}</b></td>
                    <td>
                      {{ it['model'] or "" }}
                      {% if it['name'] %}<div class="muted small">{{ it['name'] }}</div>{% endif %}
                      {% if it['ean'] %}<div class="muted small">EAN: {{ it['ean'] }}</div>{% endif %}
                    </td>
                    <td>
                      {% if locked %}
                        <span class="badge">{{ it['qty'] }}</span>
                      {% else %}
                        <form method="post" action="{{ url_for('order_item_update', order_id=o['id'], item_id=it['id']) }}" class="flex">
                          <input name="qty" value="{{ it['qty'] }}" style="width:90px;">
                          <button class="btn" type="submit">ZmieĹ„</button>
                        </form>
                      {% endif %}
                      <div class="small" style="margin-top:8px; line-height:1.6; white-space:nowrap;" title="Zrealizowano według zapisanych faktur">
                        <div><span class="muted">Zrealizowano:</span> <b>{{ it['qty'] - it['remaining_qty'] }} szt.</b></div>
                        <div><span class="muted">Pozostało:</span> <b>{{ it['remaining_qty'] }} szt.</b></div>
                      </div>
                    </td>
                    <td><span class="badge">{{ "%.2f"|format(it['net_price']) }} {{ it['currency'] or o['currency'] or 'PLN' }}</span></td>
                    <td><span class="badge">{{ "%.2f"|format(it['gross_price']) }} {{ it['currency'] or o['currency'] or 'PLN' }}</span></td>
                    <td><span class="badge">{{ "%.2f"|format(it['line_value_net']) }} {{ it['currency'] or o['currency'] or 'PLN' }}</span></td>
                    <td><span class="badge">{{ "%.2f"|format(it['line_value_gross']) }} {{ it['currency'] or o['currency'] or 'PLN' }}</span></td>
                    <td><span class="badge">{{ it['stock'] }}</span></td>
                    <td><span class="badge">{{ it['in_delivery_available'] }}</span></td>
                    <td>
                      {% if it['line_shortage'] <= 0 and it['delivery_used'] == 0 %}
                        <span class="badge">Z magazynu</span>
                      {% elif it['line_shortage'] <= 0 %}
                        <span class="badge">CzÄ™Ĺ›Ä‡ / caĹ‚oĹ›Ä‡ z Chin</span>
                      {% else %}
                        <span class="badge">Brak towaru</span>
                      {% endif %}
                    </td>
                    <td>
                      {% if not locked %}
                        <form method="post" action="{{ url_for('order_item_delete', order_id=o['id'], item_id=it['id']) }}" onsubmit="return confirm('UsunÄ…Ä‡ pozycjÄ™?')">
                          <button class="btn danger" type="submit">UsuĹ„</button>
                        </form>
                      {% else %}
                        <span class="muted">PodglÄ…d</span>
                      {% endif %}
                    </td>
                  </tr>
                {% endfor %}
                {% if items %}
                  <tr>
                    <td colspan="5" style="text-align:right;"><b>Suma netto:</b></td>
                    <td><span class="badge"><b>{{ "%.2f"|format(ns.total_net) }} {{ o['currency'] or 'PLN' }}</b></span></td>
                    <td colspan="5"></td>
                  </tr>
                  <tr>
                    <td colspan="6" style="text-align:right;"><b>Suma brutto:</b></td>
                    <td><span class="badge"><b>{{ "%.2f"|format(ns.total_gross) }} {{ o['currency'] or 'PLN' }}</b></span></td>
                    <td colspan="4"></td>
                  </tr>
                {% else %}
                  <tr><td colspan="11" class="muted">Brak pozycji w zamĂłwieniu.</td></tr>
                {% endif %}
              </tbody>
            </table>
          </div>
          </div>
        {% endblock %}
        """
        return render_template_string(tpl, title=canonical_order_no(o["id"], o["created_at"], o["order_no"]), base_url=BASE_URL, db_path=DB_PATH, o=o, items=items, architect_promo=architect_promo, saved_packing_documents=saved_packing_documents, current_document=current_document, packing_history_documents=packing_history_documents, can_edit_packing=can_edit_packing, current_package=current_package, shipment_form_version=shipment_form_version, open_selection=open_selection, pending_package=pending_package, resume_url=resume_url, invoice=dict(invoice_row) if invoice_row else None, shipment_status=shipment_status, shipment_status_error=shipment_status_error, shipment_state=shipment_state, shipment_work=shipment_work, refresh_result=refresh_result, notice=notice, notice_state=notice_state, shipment_scope=shipment_scope, inpost_status_label=inpost_tracking.status_label, inpost_result_label=inpost_tracking.result_label, inpost_notification_label=inpost_tracking.notification_label, order_url=order_url, products=products_rows, locked=(int(o["warehouse_issued"] or 0)==1 or bool(architect_promo)), order_status_label=order_status_label, order_status_css=order_status_css, canonical_order_no=canonical_order_no)




    @app.post("/orders/<int:order_id>/confirmation/resend")
    def order_confirmation_resend(order_id):
        try:
            maybe_pull_shared_from_supabase(force=True)
        except Exception:
            pass
        result = _safe_saved_order_confirmation(order_id, force=True)
        if result.get("ok"):
            return redirect(url_for("order_view", order_id=order_id, confirmation_sent="1"))
        return redirect(url_for("order_view", order_id=order_id, confirmation_error=norm(result.get("error")) or "Nieznany błąd"))



    def order_item_add_service(order_id, *, request, session=None, structured=False):
        if architect_order_redemption(order_id):
            return 'Zamówienie z kodem architekta wymaga korekty z zachowaniem historii', 409
        product_id = to_int(request.form.get("product_id"), 0)
        qty = to_int(request.form.get("qty"), 0)
        if product_id <= 0 or qty <= 0:
            return "NieprawidĹ‚owy produkt lub iloĹ›Ä‡", 400

        c = conn()
        cur = c.cursor()
        cur.execute("SELECT status, warehouse_issued,price_list,currency FROM orders WHERE id=?", (order_id,))
        o = cur.fetchone()
        if not o:
            c.close()
            abort(404)
        if int(o["warehouse_issued"] or 0) == 1:
            c.close()
            return "ZamĂłwienie wydane z magazynu jest tylko do podglÄ…du", 400

        cur.execute("SELECT sku,model FROM products WHERE id=? AND COALESCE(archived,0)=0", (product_id,))
        p = cur.fetchone()
        if not p:
            c.close()
            return "Brak produktu", 404

        price_list = normalize_client_price_list(o["price_list"])
        currency = normalize_order_currency(o["currency"] or price_list_currency(price_list))
        if price_list == "eu_eur":
            price = cur.execute("SELECT price_eur,uvp_eur FROM pricing_eur WHERE LOWER(TRIM(sku))=LOWER(TRIM(?))", (p["sku"],)).fetchone()
            unit_net = money_float(price["price_eur"]) if price else 0
            unit_gross = unit_net
            unit_retail = money_float(price["uvp_eur"]) if price else 0
        else:
            price = cur.execute("SELECT net_price,gross_price FROM pricing WHERE LOWER(TRIM(model)) IN (LOWER(TRIM(?)),LOWER(TRIM(?))) ORDER BY CASE WHEN LOWER(TRIM(model))=LOWER(TRIM(?)) THEN 0 ELSE 1 END LIMIT 1", (p["model"], p["sku"], p["model"])).fetchone()
            unit_net = money_float(price["net_price"]) if price else 0
            unit_gross = money_float(price["gross_price"]) if price else 0
            unit_retail = unit_gross
        if unit_net <= 0:
            existing_price = cur.execute("""SELECT unit_net_price,unit_gross_price,unit_retail_price,currency
                FROM order_items WHERE order_id=? AND product_id=? AND unit_net_price IS NOT NULL
                ORDER BY id DESC LIMIT 1""", (order_id, product_id)).fetchone()
            if existing_price:
                unit_net = money_float(existing_price["unit_net_price"])
                unit_gross = money_float(existing_price["unit_gross_price"] if existing_price["unit_gross_price"] is not None else unit_net)
                unit_retail = money_float(existing_price["unit_retail_price"] if existing_price["unit_retail_price"] is not None else unit_gross)
                currency = normalize_order_currency(existing_price["currency"] or currency)
        item_payload = {
                "order_id": order_id,
                "product_id": product_id,
                "sku": p["sku"],
                "qty": qty,
                "unit_net_price": unit_net,
                "unit_gross_price": unit_gross,
                "unit_retail_price": unit_retail,
                "currency": currency,
                "created_at": now_iso(),
            }
        if supabase_enabled():
            created_item = supabase_insert_row("order_items", item_payload)
            if not created_item or "id" not in created_item:
                c.close()
                return "Nie udaĹ‚o siÄ™ dodaÄ‡ pozycji do Supabase", 500
            cur.execute(
                "INSERT INTO order_items(id,order_id,product_id,sku,qty,unit_net_price,unit_gross_price,unit_retail_price,currency,created_at) VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET order_id=excluded.order_id,product_id=excluded.product_id,sku=excluded.sku,qty=excluded.qty,unit_net_price=excluded.unit_net_price,unit_gross_price=excluded.unit_gross_price,unit_retail_price=excluded.unit_retail_price,currency=excluded.currency,created_at=excluded.created_at",
                (int(created_item["id"]), order_id, product_id, p["sku"], qty, unit_net, unit_gross, unit_retail, currency, created_item.get("created_at") or now_iso())
            )
        else:
            cur.execute("""
              INSERT INTO order_items(order_id,product_id,sku,qty,unit_net_price,unit_gross_price,unit_retail_price,currency,created_at)
              VALUES(?,?,?,?,?,?,?,?,?)
            """, (order_id, product_id, p["sku"], qty, unit_net, unit_gross, unit_retail, currency, now_iso()))
        c.commit()
        c.close()
        return redirect(url_for("order_view", order_id=order_id))


    @app.post("/orders/<int:order_id>/items/add")
    def order_item_add(order_id):
        from fulfillment_operations import ui_write
        if request.method == 'POST':
            with ui_write(order_id):
                return order_item_add_service(order_id, request=request, session=session)
        return order_item_add_service(order_id, request=request, session=session)



    def order_item_update_service(order_id, item_id, *, request, session=None, structured=False):
        if architect_order_redemption(order_id):
            return 'Zamówienie z kodem architekta wymaga korekty z zachowaniem historii', 409
        qty = to_int(request.form.get("qty"), 0)
        if qty <= 0:
            return "IloĹ›Ä‡ musi byÄ‡ > 0", 400
        c = conn()
        cur = c.cursor()
        cur.execute("SELECT status, warehouse_issued FROM orders WHERE id=?", (order_id,))
        o = cur.fetchone()
        if not o:
            c.close()
            abort(404)
        if int(o["warehouse_issued"] or 0) == 1:
            c.close()
            return "ZamĂłwienie wydane z magazynu jest tylko do podglÄ…du", 400
        invoiced_qty = int(invoiced_qty_by_order_item_ids([item_id]).get(int(item_id)) or 0)
        if qty < invoiced_qty:
            c.close()
            return f"Nie moĹĽesz ustawiÄ‡ iloĹ›ci poniĹĽej juĹĽ zafakturowanej ({invoiced_qty} szt.)", 400
        cur.execute("UPDATE order_items SET qty=? WHERE id=? AND order_id=?", (qty, item_id, order_id))
        c.commit()
        c.close()

        if supabase_enabled():
            supabase_update_rows("order_items", {"qty": qty}, {"id": item_id})

        return redirect(url_for("order_view", order_id=order_id))


    @app.post("/orders/<int:order_id>/items/<int:item_id>/update")
    def order_item_update(order_id, item_id):
        from fulfillment_operations import ui_write
        if request.method == 'POST':
            with ui_write(order_id):
                return order_item_update_service(order_id, item_id, request=request, session=session)
        return order_item_update_service(order_id, item_id, request=request, session=session)




    def order_item_delete_service(order_id, item_id, *, request, session=None, structured=False):
        if architect_order_redemption(order_id):
            return 'Zamówienie z kodem architekta wymaga korekty z zachowaniem historii', 409
        c = conn()
        cur = c.cursor()
        cur.execute("SELECT status, warehouse_issued FROM orders WHERE id=?", (order_id,))
        o = cur.fetchone()
        if not o:
            c.close()
            abort(404)
        if int(o["warehouse_issued"] or 0) == 1:
            c.close()
            return "ZamĂłwienie wydane z magazynu jest tylko do podglÄ…du", 400
        invoiced_qty = int(invoiced_qty_by_order_item_ids([item_id]).get(int(item_id)) or 0)
        if invoiced_qty > 0:
            c.close()
            return f"Nie moĹĽesz usunÄ…Ä‡ pozycji, bo jest juĹĽ zafakturowana ({invoiced_qty} szt.)", 400

        if supabase_enabled():
            supabase_delete_rows("order_items", {"id": item_id})

        cur.execute("DELETE FROM order_items WHERE id=? AND order_id=?", (item_id, order_id))
        c.commit()
        c.close()
        return redirect(url_for("order_view", order_id=order_id))


    @app.post("/orders/<int:order_id>/items/<int:item_id>/delete")
    def order_item_delete(order_id, item_id):
        from fulfillment_operations import ui_write
        if request.method == 'POST':
            with ui_write(order_id):
                return order_item_delete_service(order_id, item_id, request=request, session=session)
        return order_item_delete_service(order_id, item_id, request=request, session=session)




    @app.post("/orders/<int:order_id>/delete")
    def order_delete(order_id):
        import gzip
        from contextlib import closing
        from urllib.error import HTTPError

        maybe_pull_shared_from_supabase(required=True)
        if architect_order_redemption(order_id):
            return "Zamówienia z wykorzystanym kodem nie można usunąć. Użyj anulowania z historią.", 409

        with closing(conn()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            order = c.execute(
                "SELECT order_no, status, warehouse_issued FROM orders WHERE id=?", (order_id,)
            ).fetchone()
            if order is None:
                abort(404)
            has_documents = c.execute("""
                SELECT 1 FROM invoices WHERE order_id=?
                UNION ALL SELECT 1 FROM invoice_allocations WHERE order_id=?
                LIMIT 1
            """, (order_id, order_id)).fetchone()
            if order["warehouse_issued"] or has_documents or order["status"] not in {"new", "confirmed", "cancelled"}:
                return "Zamówienie jest już w realizacji lub ma dokumenty. Użyj właściwego przebiegu korekty.", 409

            cancelled = False
            if supabase_enabled():
                identity = {"id": f"eq.{order_id}", "order_no": f"eq.{order['order_no']}"}
                filters = {**identity, "status": f"eq.{order['status']}", "warehouse_issued": "eq.0"}
                try:
                    try:
                        deleted = supabase_request(
                            "/rest/v1/orders", method="DELETE", params={**filters, "select": "id"},
                            prefer="return=representation", timeout=10,
                        )
                    except HTTPError as exc:
                        # PostgreSQL keeps orders referenced by portal requests or email history.
                        if exc.code != 409:
                            raise
                        with exc:
                            error_body = exc.read()
                            if exc.headers.get("Content-Encoding", "").strip().lower() == "gzip":
                                error_body = gzip.decompress(error_body)
                        if json.loads(error_body).get("code") != "23503":
                            raise
                        if order["status"] not in {"new", "cancelled"}:
                            return "Zamówienie ma powiązaną historię. Otwórz je i użyj anulowania.", 409
                        remote_items = supabase_request(
                            "/rest/v1/order_items",
                            params={"order_id": f"eq.{order_id}", "select": "id", "limit": 1}, timeout=10,
                        )
                        if remote_items != [] or c.execute(
                            "SELECT 1 FROM order_items WHERE order_id=? LIMIT 1", (order_id,)
                        ).fetchone():
                            return "Zamówienie ma pozycje i powiązaną historię. Otwórz je i użyj anulowania.", 409
                        updated = supabase_request(
                            "/rest/v1/orders", method="PATCH",
                            params={**filters, "select": "id,status"},
                            payload={"status": "cancelled"}, prefer="return=representation", timeout=10,
                        )
                        cancelled = updated == [{"id": order_id, "status": "cancelled"}]
                        if not cancelled:
                            return "Zamówienie zmieniło się w trakcie zapisu. Odśwież listę.", 409
                    else:
                        if deleted != [{"id": order_id}]:
                            # A previous attempt may have reached the server even if its response was lost.
                            remaining = supabase_request(
                                "/rest/v1/orders", params={**identity, "select": "id"}, timeout=10,
                            )
                            if remaining != []:
                                return "Zamówienie zmieniło się w trakcie zapisu. Odśwież listę.", 409
                except Exception:
                    app.logger.exception("ORDER_DELETE_SYNC_FAILED order_id=%s", order_id)
                    return "Nie potwierdzono usunięcia zamówienia w chmurze. Odśwież listę i spróbuj ponownie.", 503

            if cancelled:
                c.execute("UPDATE orders SET status='cancelled' WHERE id=?", (order_id,))
            else:
                c.execute("DELETE FROM order_items WHERE order_id=?", (order_id,))
                c.execute("DELETE FROM orders WHERE id=?", (order_id,))

        return redirect(url_for("orders", **({"removed_from_active": "1"} if cancelled else {})))


    @app.post("/orders/<int:order_id>/status")
    def order_status_update(order_id):
        new_status = norm(request.form.get("status")).lower()
        # Status "shipped" można nadać wyłącznie osobnym formularzem,
        # który wymaga numeru przesyłki i wysyła powiadomienie do klienta.
        from order_write import STATUSES, transition
        allowed = STATUSES
        if new_status not in allowed:
            return "NieprawidĹ‚owy status", 400

        c = conn()
        try:
            changed = transition(c, order_id, new_status, make_qr=make_qr_data_url,
                                 canonical_number=canonical_order_no)
        except LookupError:
            c.close()
            abort(404)
        qr_data_url = changed['qr_data_url']
        warehouse_issued = changed['warehouse_issued']
        c.commit()
        c.close()

        if supabase_enabled():
            try:
                supabase_update_rows(
                    "orders",
                    {"status": new_status, "qr_data_url": qr_data_url, "warehouse_issued": warehouse_issued},
                    {"id": order_id}
                )
            except Exception:
                pass


        if norm(request.form.get("return_to")).lower() == "dashboard":
            return redirect(url_for("home"))
        return redirect(url_for("order_view", order_id=order_id))




    @app.get("/orders/<int:order_id>/issue")
    def order_issue(order_id):
        # Stara ręczna akcja jest wyłączona. Stan schodzi podczas pełnego
        # zafakturowania zamówienia.
        return redirect(url_for("order_view", order_id=order_id))




    @app.get("/orders/<int:order_id>/print")
    def order_print(order_id):
        c = conn()
        cur = c.cursor()
        cur.execute("SELECT * FROM orders WHERE id=?", (order_id,))
        o = cur.fetchone()
        if not o:
            c.close()
            abort(404)

        cur.execute("""
          SELECT oi.sku, oi.qty, p.model, p.name, COALESCE(s.qty,0) AS stock
          FROM order_items oi
          JOIN products p ON p.id=oi.product_id
          LEFT JOIN stock s ON s.product_id=p.id
          WHERE oi.order_id=?
          ORDER BY oi.id
        """, (order_id,))
        items = cur.fetchall()
        c.close()

        in_stock = []
        missing = []
        total_qty = 0
        total_missing_qty = 0
        for it in items:
            need = int(it["qty"])
            have = int(it["stock"])
            row = {
                "sku": it["sku"],
                "model": it["model"] or "",
                "name": it["name"] or "",
                "qty": need,
                "stock": have,
                "missing": max(0, need - have),
            }
            total_qty += need
            total_missing_qty += row["missing"]
            if have >= need:
                in_stock.append(row)
            else:
                missing.append(row)

        buf = io.BytesIO()
        w = 210 * mm
        h = 297 * mm
        cpdf = canvas.Canvas(buf, pagesize=(w, h))
        pdf_font, pdf_font_bold = get_pdf_font_names()

        y = h - 18 * mm
        cpdf.setFont(pdf_font_bold, 14)
        cpdf.drawString(15 * mm, y, f"Wydruk zamĂłwienia: {order_display_no(o['id'], o['created_at'], o['order_no'], o['note'])}")
        y -= 7 * mm
        cpdf.setFont(pdf_font, 10)
        cpdf.drawString(15 * mm, y, f"Klient: {o['customer_name']}")
        y -= 5 * mm
        cpdf.drawString(15 * mm, y, f"Data: {o['created_at']}")
        y -= 6 * mm
        cpdf.setFont(pdf_font_bold, 10)
        cpdf.drawString(15 * mm, y, f"ĹÄ…czna liczba sztuk w zamĂłwieniu: {total_qty}")
        y -= 5 * mm
        cpdf.setFont(pdf_font, 10)
        cpdf.drawString(15 * mm, y, f"ĹÄ…czny brak na stanie: {total_missing_qty}")

        def draw_section(title, rows, y_pos, show_missing=False):
            cpdf.setFont(pdf_font_bold, 11)
            cpdf.drawString(15 * mm, y_pos, title)
            y_pos -= 6 * mm
            cpdf.setFont(pdf_font_bold, 9)
            cpdf.drawString(15 * mm, y_pos, "SKU")
            cpdf.drawString(55 * mm, y_pos, "Model/Nazwa")
            cpdf.drawString(160 * mm, y_pos, "IloĹ›Ä‡")
            if show_missing:
                cpdf.drawString(176 * mm, y_pos, "Brak")
            y_pos -= 5 * mm
            cpdf.setFont(pdf_font, 9)
            for r in rows:
                label = (r['model'] or r['name'] or "")[:48]
                cpdf.drawString(15 * mm, y_pos, r['sku'])
                cpdf.drawString(55 * mm, y_pos, label)
                cpdf.drawRightString(173 * mm, y_pos, str(r['qty']))
                if show_missing:
                    cpdf.drawRightString(195 * mm, y_pos, str(r['missing']))
                y_pos -= 5 * mm
                if y_pos < 20 * mm:
                    cpdf.showPage()
                    y_pos = h - 20 * mm
                    cpdf.setFont(pdf_font, 9)
            return y_pos

        y -= 10 * mm
        y = draw_section("Produkty w magazynie", in_stock, y, show_missing=False)
        y -= 6 * mm
        y = draw_section("Brak na stanie", missing, y, show_missing=True)

        cpdf.showPage()
        cpdf.save()
        buf.seek(0)
        fname = safe_filename(canonical_order_no(o["id"], o["created_at"], o["order_no"])) + "_druk_zamowienia.pdf"
        return send_file(buf, mimetype="application/pdf", as_attachment=True, download_name=fname)




    @app.get("/orders/<int:order_id>/label")
    def order_label(order_id):
        c = conn()
        cur = c.cursor()
        cur.execute("SELECT * FROM orders WHERE id=?", (order_id,))
        o = cur.fetchone()
        c.close()
        if not o:
            abort(404)

        # Etykieta 30x50 ma zawsze uĹĽywaÄ‡ aktualnego QR z poprawnym numerem ZAM-...
        # i nadpisywaÄ‡ stare QR-y wygenerowane kiedy zamĂłwienie miaĹ‚o jeszcze TEMP.
        qr_data_url = make_qr_data_url(canonical_order_no(o["id"], o["created_at"], o["order_no"]))

        c = conn()
        cur = c.cursor()
        cur.execute("UPDATE orders SET qr_data_url=? WHERE id=?", (qr_data_url, order_id))
        c.commit()
        c.close()
        if supabase_enabled():
            try:
                supabase_update_rows("orders", {"qr_data_url": qr_data_url}, {"id": order_id})
            except Exception:
                pass

        # PDF 30x50 mm
        w = 30 * mm
        h = 50 * mm

        buf = io.BytesIO()
        cpdf = canvas.Canvas(buf, pagesize=(w, h))

        # Umieszczenie QR
        qr_bytes = b""
        if qr_data_url.startswith("data:image"):
            try:
                qr_bytes = base64.b64decode(qr_data_url.split(",", 1)[1])
            except Exception:
                qr_bytes = b""

        if not qr_bytes:
            fallback_qr = make_qr_data_url(canonical_order_no(o["id"], o["created_at"], o["order_no"]))
            if fallback_qr.startswith("data:image"):
                qr_bytes = base64.b64decode(fallback_qr.split(",", 1)[1])

        qr_buf = io.BytesIO(qr_bytes)
        qr_img = ImageReader(qr_buf)

        # QR na gĂłrze (wiÄ™kszy), dane poniĹĽej
        margin = 2 * mm
        qr_size = 26 * mm  # zostaje margines
        cpdf.drawImage(qr_img, margin, h - margin - qr_size, width=qr_size, height=qr_size, preserveAspectRatio=True, mask='auto')

        # Dane zamawiajÄ…cego + nr zamĂłwienia
        pdf_font, pdf_font_bold = get_pdf_font_names()
        text_y = h - margin - qr_size - 2*mm
        max_text_width = w - (2 * margin)

        def wrap_pdf_text(value, font_name, font_size, max_width):
            words = str(value or "").split()
            if not words:
                return []
            lines = []
            current = words[0]
            for word in words[1:]:
                test = current + " " + word
                if pdfmetrics.stringWidth(test, font_name, font_size) <= max_width:
                    current = test
                else:
                    lines.append(current)
                    current = word
            lines.append(current)
            return lines

        customer_lines = wrap_pdf_text((o["customer_name"] or "")[:60], pdf_font_bold, 6.2, max_text_width)
        if not customer_lines:
            customer_lines = [""]

        cpdf.setFont(pdf_font_bold, 6.2)
        cpdf.drawString(margin, text_y, customer_lines[0][:60])

        order_no_value = order_display_no(o['id'], o['created_at'], o['order_no'], o['note'])
        order_no_lines = [f"Nr: {order_no_value}"]

        if pdfmetrics.stringWidth(order_no_lines[0], pdf_font_bold, 5.1) > max_text_width:
            order_no_lines = [f"Nr: {order_no_value[:13]}", order_no_value[13:]]

        cpdf.setFont(pdf_font_bold, 5.1)
        cpdf.drawString(margin, text_y - 3.2*mm, order_no_lines[0])
        extra_offset_mm = 0
        if len(order_no_lines) > 1 and order_no_lines[1].strip():
            cpdf.drawString(margin, text_y - 6.0*mm, order_no_lines[1].strip())
            extra_offset_mm = 2.8

        cpdf.setFont(pdf_font, 6.0)
        addr = (o["customer_address"] or "").strip()
        phone = (o["customer_phone"] or "").strip()

        lines = []
        if addr:
            # podziel na linie i dodatkowo Ĺ‚am dĹ‚ugie
            for ln in addr.splitlines():
                ln = ln.strip()
                if not ln:
                    continue
                while len(ln) > 42:
                    lines.append(ln[:42])
                    ln = ln[42:]
                lines.append(ln)
        if phone:
            lines.append(f"Tel: {phone}")

        y = text_y - (6.8 + extra_offset_mm)*mm
        for ln in lines[:6]:
            cpdf.drawString(margin, y, ln)
            y -= 3.2*mm

        cpdf.showPage()
        cpdf.save()
        buf.seek(0)

        fname = safe_filename(canonical_order_no(o["id"], o["created_at"], o["order_no"])) + "_label_30x50.pdf"
        return send_file(buf, mimetype="application/pdf", as_attachment=True, download_name=fname)




    @app.route("/api/client/orders", methods=["GET", "POST", "OPTIONS"])
    def api_client_orders_create():
        """Create the complete order and send its email in one backend request."""
        if not _client_order_origin_allowed():
            return jsonify(ok=False, error="Niedozwolone źródło żądania"), 403
        if request.method == "OPTIONS":
            return ("", 204)

        if request.method == "GET":
            if not supabase_enabled():
                return jsonify(ok=False, error="Brak połączenia z zamówieniami"), 503
            rows = supabase_request('/rest/v1/orders', params={
                'select':'id,order_no,qr_data_url,status,created_at,customer_name,customer_email,note,currency,price_list,tracking_no,carrier,packed_at,shipped_at',
                'customer_id':f'eq.{g.client_customer_id}',
                'order':'id.desc','limit':200}, timeout=20) or []
            return jsonify(ok=True, orders=rows)

        if not supabase_enabled():
            app.logger.error("Odrzucono zamówienie klienta: brak konfiguracji Supabase")
            return jsonify(ok=False, error="Brak konfiguracji połączenia z Supabase"), 503

        data = request.get_json(silent=True) or {}
        client_user = _authenticated_client_user()
        if not client_user:
            app.logger.warning("Odrzucono zamówienie klienta: brak lub nieważny token")
            return jsonify(ok=False, error="Brak autoryzacji"), 401

        customer_email = client_user["email"]
        customer_name = client_user["name"]
        note = norm(data.get("note"))
        architect_code = norm(data.get("architect_code")).upper()
        if architect_code:
            g.architect_program_write = True
        idempotency_key = norm(request.headers.get("Idempotency-Key"))
        try:
            uuid.UUID(idempotency_key)
        except Exception:
            return jsonify(ok=False, error="Brak lub niepoprawny Idempotency-Key"), 400

        def architect_replay_matches(saved_order_id):
            replay = supabase_request("/rest/v1/architect_code_redemptions", params={
                "select": "code_id,distributor_id,redeemed_by_user_id,request_items",
                "order_id": f"eq.{saved_order_id}", "limit": 1,
            }, timeout=10) or []
            if not replay:
                return not architect_code
            if not architect_code or not isinstance(data.get("items"), list):
                return False
            replay_code = supabase_request("/rest/v1/architect_codes", params={
                "select": "code", "id": f"eq.{replay[0]['code_id']}", "limit": 1,
            }, timeout=10) or []
            raw = data["items"]
            expected = [{"product_id": x.get("product_id"), "qty": x.get("qty")}
                        for x in raw if isinstance(x, dict)]
            return (len(expected) == len(raw) and bool(replay_code)
                    and replay_code[0].get("code") == architect_code
                    and replay[0].get("request_items") == expected
                    and replay[0].get("redeemed_by_user_id") == client_user["id"]
                    and to_int(replay[0].get("distributor_id"), 0) == to_int(g.client_customer_id, 0))

        if architect_code:
            # The PostgreSQL function validates the distributor, code, products,
            # prices and idempotency in one transaction. The staging warehouse's
            # SQLite cache can be unavailable while a full IKUGO pull is running;
            # it must not prevent this remote-first order from being committed.
            raw_items = data.get("items")
            if not isinstance(raw_items, list) or not 1 <= len(raw_items) <= 100:
                return jsonify(ok=False, error="Zamówienie musi zawierać od 1 do 100 pozycji"), 400
            items_for_rpc = []
            for item in raw_items:
                if (not isinstance(item, dict) or isinstance(item.get("product_id"), bool)
                        or not isinstance(item.get("product_id"), int) or item["product_id"] <= 0
                        or isinstance(item.get("qty"), bool)
                        or not isinstance(item.get("qty"), int) or item["qty"] <= 0):
                    return jsonify(ok=False, error="Nieprawidłowa pozycja zamówienia"), 400
                items_for_rpc.append({"product_id": item["product_id"], "qty": item["qty"]})
            customer_id = to_int(g.client_customer_id, 0)
            if customer_id <= 0:
                return jsonify(ok=False, error="Brak powiązanego dystrybutora"), 403

            def saved_architect_order():
                rows = supabase_request("/rest/v1/orders", params={
                    "select": "id,order_no,customer_id",
                    "idempotency_key": f"eq.{idempotency_key}", "limit": 1,
                }, timeout=10) or []
                return rows[0] if rows else None

            try:
                existing = saved_architect_order()
                if existing:
                    if (to_int(existing.get("customer_id"), 0) != customer_id
                            or not architect_replay_matches(existing["id"])):
                        return jsonify(ok=False, error="Konflikt Idempotency-Key"), 409
                    return jsonify(ok=True, duplicate=True,
                                   order={"id": existing["id"], "order_no": existing["order_no"]},
                                   email=architect_order_email.order_status(supabase_request, existing["id"]))
                order_id = to_int(supabase_request(
                    "/rest/v1/rpc/architect_create_discounted_order", method="POST",
                    payload={"p_auth_user_id": client_user["id"],
                             "p_customer_id": customer_id, "p_code": architect_code,
                             "p_idempotency_key": idempotency_key,
                             "p_items": items_for_rpc, "p_note": note}, timeout=30), 0)
                if order_id <= 0:
                    raise RuntimeError("Nie otrzymano numeru zamówienia")
                saved = saved_architect_order()
                order_no = saved["order_no"] if saved else make_order_no(order_id, now_iso())
                return jsonify(ok=True, order={"id": order_id, "order_no": order_no},
                               email=architect_order_email.order_status(supabase_request, order_id))
            except Exception:
                # A lost HTTP response can follow a committed SQL transaction.
                # Reconcile by the same key before reporting an error.
                try:
                    saved = saved_architect_order()
                    if saved and to_int(saved.get("customer_id"), 0) == customer_id \
                            and architect_replay_matches(saved["id"]):
                        return jsonify(ok=True, duplicate=True, recovered=True,
                                       order={"id": saved["id"], "order_no": saved["order_no"]},
                                       email=architect_order_email.order_status(supabase_request, saved["id"]))
                except Exception:
                    pass
                app.logger.exception("Błąd transakcyjnego zamówienia architekta user_id=%s", client_user["id"])
                return jsonify(ok=False, error="Nie udało się zapisać zamówienia z kodem"), 500

        try:
            if architect_code:
                # The code RPC checks prices, distributor and stock atomically.
                # Only the local product lookup below needs a current snapshot;
                # avoid blocking on unrelated IKUGO tables in an isolated stage.
                snapshot = pull_shared_tables_from_supabase(
                    force=True, delete_missing=False,
                    tables=(("customers", "id"), ("products", "id")),
                )
                if not snapshot.get("ok"):
                    raise RuntimeError("Niepełny odczyt klientów lub produktów")
            else:
                maybe_pull_shared_from_supabase(force=True)
        except Exception as exc:
            app.logger.error("Nie udało się odświeżyć danych Supabase przed zamówieniem: %s", exc)
            return jsonify(ok=False, error="Nie udało się odświeżyć danych produktów"), 503

        existing = _order_by_idempotency_key(idempotency_key)
        if existing:
            if (to_int(existing.get("customer_id"), 0) != to_int(g.client_customer_id, 0)
                    or (not architect_code and norm(existing.get("customer_email")).lower() != customer_email)):
                return jsonify(ok=False, error="Konflikt Idempotency-Key"), 409
            if not architect_replay_matches(existing["id"]):
                return jsonify(ok=False, error="Konflikt Idempotency-Key"), 409
            app.logger.info("Ponowiono request user_id=%s order_id=%s idempotency_key=%s", client_user["id"], existing["id"], idempotency_key)
            return jsonify(ok=True, duplicate=True, order={"id": existing["id"], "order_no": existing["order_no"]}, email=_safe_saved_order_confirmation(int(existing["id"])))

        raw_items = data.get("items")
        if not isinstance(raw_items, list) or not raw_items:
            return jsonify(ok=False, error="Zamówienie nie zawiera pozycji"), 400
        if len(raw_items) > 100:
            return jsonify(ok=False, error="Zamówienie może zawierać maksymalnie 100 pozycji"), 400

        try:
            profile = _client_profile_for_email(customer_email)
            catalog_rows = _client_stock_catalog_rows(profile)
        except Exception as exc:
            app.logger.error("Nie udało się ustalić cennika klienta przed zamówieniem: %s", type(exc).__name__)
            return jsonify(ok=False, error="Nie udało się pobrać aktualnego cennika klienta"), 503
        customer_name = norm(profile.get("name")) or customer_name
        catalog_by_product_id = {to_int(row.get("product_id"), 0): row for row in catalog_rows}

        items = []
        c = conn()
        try:
            cur = c.cursor()
            for item in raw_items:
                if not isinstance(item, dict):
                    return jsonify(ok=False, error="Nieprawidłowa pozycja zamówienia"), 400
                product_id = item.get("product_id")
                qty = item.get("qty")
                if isinstance(product_id, bool) or not isinstance(product_id, int) or product_id <= 0:
                    return jsonify(ok=False, error="Nieprawidłowy identyfikator produktu"), 400
                if isinstance(qty, bool) or not isinstance(qty, int) or qty <= 0:
                    label = norm(item.get("sku")) or str(product_id)
                    return jsonify(ok=False, error=f"Nieprawidłowa ilość dla produktu {label}"), 400
                cur.execute("SELECT id, sku, name FROM products WHERE id=? AND COALESCE(archived,0)=0 LIMIT 1", (product_id,))
                product = cur.fetchone()
                if not product:
                    return jsonify(ok=False, error=f"Nie istnieje produkt ID {product_id}"), 400
                submitted_sku = norm(item.get("sku"))
                if submitted_sku and submitted_sku.lower() != norm(product["sku"]).lower():
                    return jsonify(ok=False, error=f"Produkt ID {product_id} nie odpowiada SKU {submitted_sku}"), 400
                catalog_row = catalog_by_product_id.get(product_id) or {}
                if not catalog_row.get("price_available"):
                    return jsonify(ok=False, error=f"Brak ceny w cenniku klienta dla SKU {product['sku']}"), 400
                items.append({
                    "product_id": product_id,
                    "qty": qty,
                    "unit_net_price": money_float(catalog_row.get("net_price")),
                    "unit_gross_price": money_float(catalog_row.get("gross_price")),
                    "unit_retail_price": money_float(catalog_row.get("retail_price")),
                    "currency": normalize_order_currency(catalog_row.get("currency")),
                })
        finally:
            c.close()

        try:
            if architect_code:
                if profile.get("price_list") != "pln":
                    return jsonify(ok=False, error="Kod działa tylko dla cennika PLN"), 400
                order_id = to_int(supabase_request(
                    "/rest/v1/rpc/architect_create_discounted_order", method="POST",
                    payload={
                        "p_auth_user_id": client_user["id"],
                        "p_customer_id": profile["id"], "p_code": architect_code,
                        "p_idempotency_key": idempotency_key,
                        "p_items": [{"product_id": x["product_id"], "qty": x["qty"]} for x in items],
                        "p_note": note,
                    }, timeout=30), 0)
                if order_id <= 0:
                    raise RuntimeError("Nie otrzymano numeru zamówienia")
                # The remote PostgreSQL transaction is committed at this point.
                # A local cache refresh or email failure must not turn a saved
                # order into a failed response or trigger a second redemption.
                try:
                    snapshot = pull_shared_tables_from_supabase(
                        force=True, delete_missing=False,
                        tables=(("orders", "id"), ("order_items", "id")),
                    )
                    if not snapshot.get("ok"):
                        raise RuntimeError("Niepełny odczyt zapisanego zamówienia")
                    email_result = _safe_saved_order_confirmation(order_id)
                except Exception:
                    app.logger.exception("Zamówienie architekta zapisane, ale lokalna synchronizacja nie powiodła się")
                    email_result = {"ok": False, "pending_retry": True}
                order_rows = supabase_request("/rest/v1/orders", params={
                    "select": "order_no", "id": f"eq.{order_id}", "limit": 1,
                }, timeout=10) or []
                order_no = order_rows[0]["order_no"] if order_rows else make_order_no(order_id, now_iso())
                return jsonify(ok=True, order={"id": order_id, "order_no": order_no}, email=email_result)
            order_id = remote_first_create_order(
                profile.get("id"), customer_name, norm(profile.get("address")),
                norm(profile.get("phone")), customer_email, note, items,
                idempotency_key=idempotency_key,
                price_list=profile.get("price_list", "pln"),
                currency=profile.get("currency", "PLN"),
            )
            email_result = _safe_saved_order_confirmation(order_id)
            c = conn()
            try:
                cur = c.cursor()
                cur.execute("SELECT order_no FROM orders WHERE id=?", (order_id,))
                row = cur.fetchone()
                order_no = row["order_no"] if row else make_order_no(order_id, now_iso())
            finally:
                c.close()
            app.logger.info("Utworzono zamówienie user_id=%s order_id=%s order_no=%s items=%s email_ok=%s", client_user["id"], order_id, order_no, len(items), bool(email_result.get("ok")))
            return jsonify(ok=True, order={"id": order_id, "order_no": order_no}, email=email_result)
        except Exception as exc:
            # remote_first_create_order może zdążyć zapisać rekord w Supabase, a
            # następnie utracić połączenie podczas lokalnego odświeżenia. Pobieramy
            # stan ponownie i rozpoznajemy zamówienie po niezmiennym kluczu, zamiast
            # zwracać klientowi fałszywy błąd 500.
            if not architect_code:
                try:
                    maybe_pull_shared_from_supabase(force=True)
                except Exception:
                    pass
            existing = _order_by_idempotency_key(idempotency_key)
            if existing:
                if (to_int(existing.get("customer_id"), 0) != to_int(g.client_customer_id, 0)
                        or (not architect_code and norm(existing.get("customer_email")).lower() != customer_email)):
                    return jsonify(ok=False, error="Konflikt Idempotency-Key"), 409
                if not architect_replay_matches(existing["id"]):
                    return jsonify(ok=False, error="Konflikt Idempotency-Key"), 409
                app.logger.info("Konflikt idempotencji user_id=%s order_id=%s", client_user["id"], existing["id"])
                return jsonify(ok=True, duplicate=True, recovered=True, order={"id": existing["id"], "order_no": existing["order_no"]}, email=_safe_saved_order_confirmation(int(existing["id"])))
            app.logger.exception("Błąd tworzenia zamówienia user_id=%s items=%s", client_user["id"], len(items))
            return jsonify(ok=False, error=("Nie udało się zapisać zamówienia z kodem" if architect_code else str(exc))), 500




    @app.route("/api/client_order_email", methods=["POST", "OPTIONS"])
    def api_client_order_email():
        if not _client_order_origin_allowed():
            return jsonify(ok=False, error="Niedozwolone źródło żądania"), 403
        if request.method == "OPTIONS":
            return ("", 204)

        return jsonify(
            ok=False,
            error="Ten endpoint został wyłączony. Zamówienie i potwierdzenie obsługuje /api/client/orders.",
        ), 410





    @app.get("/api/order_lookup")
    def api_order_lookup():
        try:
            return _api_order_lookup_impl()
        except Exception as exc:
            app.logger.exception("Błąd szczegółów zamówienia klienta: %s", exc)
            return jsonify(ok=False, error="Nie udało się pobrać szczegółów zamówienia"), 500




    @app.get("/api/client/orders/<int:order_id>/pdf")
    def api_client_order_pdf(order_id: int):
        try:
            return _api_client_order_pdf_impl(order_id)
        except Exception as exc:
            app.logger.exception("Błąd PDF zamówienia klienta order_id=%s: %s", order_id, exc)
            return jsonify(ok=False, error="Nie udało się przygotować PDF zamówienia"), 500




    @app.get("/api/client/orders/<int:order_id>/pdf-retail")
    def api_client_order_pdf_retail(order_id: int):
        try:
            return _api_client_order_pdf_impl(order_id, retail_prices=True)
        except Exception as exc:
            app.logger.exception("Błąd PDF detal zamówienia klienta order_id=%s: %s", order_id, exc)
            return jsonify(ok=False, error="Nie udało się przygotować PDF detal zamówienia"), 500




    @app.route("/orders/<int:order_id>/proforma", methods=["GET", "POST"])
    def order_proforma(order_id: int):
        """Generate a foreign-customer proforma without creating a Polish invoice/KSeF record."""
        maybe_pull_shared_from_supabase()
        c = conn()
        try:
            cur = c.cursor()
            cur.execute("SELECT * FROM orders WHERE id=? LIMIT 1", (order_id,))
            row = cur.fetchone()
            if not row:
                return "Nie znaleziono zamówienia", 404
            order = dict(row)
            if normalize_order_currency(order.get("currency")) != "EUR":
                return "Proforma EUR jest dostępna wyłącznie dla zamówień zagranicznych", 400
            if request.method == "POST":
                from foreign_shipping import shipping_amount
                try:
                    shipping = shipping_amount(request.form.get("shipping_cost_eur"))
                except ValueError as exc:
                    return str(exc), 400
                cur.execute("UPDATE orders SET shipping_cost_eur=? WHERE id=?", (float(shipping), order_id))
                c.commit()
                order["shipping_cost_eur"] = float(shipping)
            items = _client_order_items_local(c, order)
            company_row = cur.execute("SELECT * FROM company_profile WHERE id=1").fetchone()
            company = dict(company_row) if company_row else {}
        finally:
            c.close()
        if request.method == "POST" and supabase_enabled():
            try:
                sync_local_rows_to_supabase("orders", "id", [order_id])
            except Exception:
                app.logger.exception("PROFORMA_SHIPPING_SYNC_FAILED order_id=%s", order_id)
                abort(503, description="Nie potwierdzono zapisu kosztu wysyłki. Ponów pobranie proformy.")
        try:
            profile = _client_profile_for_email(order.get("customer_email"))
            language = normalize_client_language(profile.get("language"))
            order["customer_tax_no"] = profile.get("nip") or ""
            order["customer_name"] = profile.get("name") or order.get("customer_name")
            order["customer_address"] = profile.get("address") or order.get("customer_address")
            order["customer_phone"] = profile.get("phone") or order.get("customer_phone")
        except Exception:
            language = "en"
        import payment_bank
        try:
            bank = payment_bank.foreign_bank()
        except payment_bank.BankConfigurationError as exc:
            abort(409, description=str(exc))
        company["pdf_font"], company["pdf_font_bold"] = get_pdf_font_names()
        pdf_buffer, filename = generate_proforma_pdf(
            order,
            items,
            company,
            language=language,
            logo_path=find_logo_path(),
            iban=payment_bank.display_iban(bank['iban']),
            bic=bank['bic'],
            bank_name=bank['bank_name'],
            place=norm(os.environ.get("PROFORMA_PLACE") or "Kotuszów"),
        )
        return send_file(pdf_buffer, mimetype="application/pdf", as_attachment=True, download_name=filename, max_age=0)




    @app.get("/orders/by-code/<path:token>")
    def order_by_code(token):
        maybe_pull_shared_from_supabase()
        c = conn()
        cur = c.cursor()
        cur.execute("SELECT id, order_no, created_at FROM orders WHERE order_no=? LIMIT 1", (norm(token),))
        row = cur.fetchone()
        if not row:
            cur.execute("SELECT id, order_no, created_at FROM orders ORDER BY id DESC")
            all_rows = cur.fetchall()
            for r in all_rows:
                if canonical_order_no(r["id"], r["created_at"], r["order_no"]) == norm(token):
                    row = r
                    break
        c.close()
        if not row:
            return "Nie znaleziono zamĂłwienia", 404
        return redirect(url_for("order_view", order_id=row["id"]))




    @app.get("/orders/scan")
    def order_scan():
        tpl = r"""
        {% extends "base.html" %}
        {% block content %}
          <style>
            #qrScannerModal.hidden{display:none}
          </style>

          <div class="card">
            <h1 id="openQrScanner" style="cursor:pointer;text-decoration:underline;">Skanuj QR zamĂłwienia</h1>
            <div>
              <input id="orderCodeInput" placeholder="Wklej kod zamĂłwienia ZAM-... albo kliknij â€žSkanuj QR zamĂłwieniaâ€ť" />
              <button id="btnShowOrderByCode" class="btn primary" type="button" style="margin-top:8px">PokaĹĽ zamĂłwienie</button>
            </div>
            <div id="orderScanOut" class="muted" style="margin-top:10px"></div>
          </div>

          <div id="qrScannerModal" class="hidden" style="position:fixed;inset:0;background:rgba(0,0,0,.72);z-index:9999;padding:16px;box-sizing:border-box;">
            <div style="max-width:420px;margin:4vh auto;background:#fff;border-radius:16px;padding:12px;">
              <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;margin-bottom:8px;">
                <b>Skanuj QR</b>
                <button id="closeQrScanner" class="btn" type="button">Zamknij</button>
              </div>
              <div class="muted" style="margin-bottom:8px;">Uruchamia siÄ™ tylko tylny aparat.</div>
              <div id="orderQrReader" style="width:100%;min-height:280px;"></div>
            </div>
          </div>

          <script src="https://unpkg.com/html5-qrcode" type="text/javascript"></script>
          <script>
            const $ = (id)=>document.getElementById(id);

            function parseOrderCode(value){
              const raw = String(value || '').trim();
              if(!raw) return '';

              const match = raw.match(/ZAM-[0-9]{6}[0-9]+|ZAM-[0-9]{8}-[A-Z0-9-]+/i);
              if(match) return match[0].toUpperCase();

              try {
                const url = new URL(raw);
                const fromPath = url.pathname.match(/ZAM-[0-9]{6}[0-9]+|ZAM-[0-9]{8}-[A-Z0-9-]+/i);
                if(fromPath) return fromPath[0].toUpperCase();
              } catch(e) {}

              return raw.toUpperCase();
            }

            function showOrderByCode(rawCode){
              const code = parseOrderCode(rawCode || $('orderCodeInput').value || '');
              if(!code){
                $('orderScanOut').innerHTML = '<div class="muted">Wpisz albo zeskanuj kod ZAM-...</div>';
                return;
              }
              window.location.href = '/orders/by-code/' + encodeURIComponent(code);
            }

            $('btnShowOrderByCode').onclick = () => showOrderByCode();

            let orderQrScanner = null;
            let orderQrScannerRunning = false;

            async function startOrderQrScanner(){
              if(!window.Html5Qrcode) return;
              if(!orderQrScanner){
                orderQrScanner = new Html5Qrcode('orderQrReader');
              }
              if(orderQrScannerRunning) return;

              const onSuccess = async (decodedText) => {
                const parsedCode = parseOrderCode(decodedText);
                $('orderCodeInput').value = parsedCode || decodedText;
                await stopOrderQrScanner();
                $('qrScannerModal').classList.add('hidden');
                showOrderByCode(parsedCode || decodedText);
              };

              try {
                await orderQrScanner.start(
                  { facingMode: { exact: 'environment' } },
                  { fps: 10, qrbox: 220, aspectRatio: 1.0 },
                  onSuccess,
                  () => {}
                );
                orderQrScannerRunning = true;
              } catch (e1) {
                try {
                  await orderQrScanner.start(
                    { facingMode: 'environment' },
                    { fps: 10, qrbox: 220, aspectRatio: 1.0 },
                    onSuccess,
                    () => {}
                  );
                  orderQrScannerRunning = true;
                } catch (e2) {
                  $('orderScanOut').innerHTML = '<div class="muted">Nie udaĹ‚o siÄ™ uruchomiÄ‡ tylnego aparatu.</div>';
                  $('qrScannerModal').classList.add('hidden');
                }
              }
            }

            async function stopOrderQrScanner(){
              try {
                if(orderQrScanner && orderQrScannerRunning){
                  await orderQrScanner.stop();
                  await orderQrScanner.clear();
                }
              } catch (e) {}
              orderQrScannerRunning = false;
            }

            $('openQrScanner').onclick = async () => {
              $('qrScannerModal').classList.remove('hidden');
              await startOrderQrScanner();
            };

            $('closeQrScanner').onclick = async () => {
              await stopOrderQrScanner();
              $('qrScannerModal').classList.add('hidden');
            };

            $('qrScannerModal').onclick = async (e) => {
              if(e.target && e.target.id === 'qrScannerModal'){
                await stopOrderQrScanner();
                $('qrScannerModal').classList.add('hidden');
              }
            };

            window.addEventListener('beforeunload', () => {
              stopOrderQrScanner();
            });
          </script>
        {% endblock %}
        """
        return render_template_string(tpl, title="Skan QR", base_url=BASE_URL, db_path=DB_PATH)




    exported = {'order_item_add_service': order_item_add_service, 'order_item_update_service': order_item_update_service, 'order_item_delete_service': order_item_delete_service, 'stock_issue_audit': stock_issue_audit, 'stock_issue_repair': stock_issue_repair, 'orders': orders, 'order_new': order_new, 'order_create': order_create, 'order_view': order_view, 'order_confirmation_resend': order_confirmation_resend, 'order_item_add': order_item_add, 'order_item_update': order_item_update, 'order_item_delete': order_item_delete, 'order_delete': order_delete, 'order_status_update': order_status_update, 'order_issue': order_issue, 'order_print': order_print, 'order_label': order_label, 'api_client_orders_create': api_client_orders_create, 'api_client_order_email': api_client_order_email, 'api_order_lookup': api_order_lookup, 'api_client_order_pdf': api_client_order_pdf, 'api_client_order_pdf_retail': api_client_order_pdf_retail, 'order_proforma': order_proforma, 'order_by_code': order_by_code, 'order_scan': order_scan}
    globals().update(exported)
    return exported
