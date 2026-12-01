import pytest

import app as backend


@pytest.fixture()
def order_view_db(tmp_path, monkeypatch):
    monkeypatch.setattr(backend, "DB_PATH", str(tmp_path / "order-view.db"))
    monkeypatch.setattr(backend, "supabase_enabled", lambda: False)
    monkeypatch.setattr(backend, "maybe_pull_shared_from_supabase", lambda *args, **kwargs: None)
    backend.init_db()
    backend.app.secret_key = "order-view-test"
    return backend.app.test_client()


@pytest.mark.parametrize(
    ("stock_qty", "shows_shortage"),
    [
        (7, False),
        (1, False),  # this order owns its reservation
        (0, True),
    ],
)
def test_order_view_uses_available_stock(order_view_db, stock_qty, shows_shortage):
    db = backend.conn()
    now = backend.now_iso()
    db.execute(
        "INSERT INTO products(id,sku,model,name,created_at) VALUES(1,?,?,?,?)",
        ("CH011-BB-128162", "CH011-BB-128162", "Uchwyt", now),
    )
    db.execute("INSERT INTO stock(product_id,qty) VALUES(1,?)", (stock_qty,))
    db.execute(
        """INSERT INTO orders(
             id,order_no,customer_name,status,created_at,warehouse_issued,currency
           ) VALUES(1,'ZAM-1','Klient','confirmed',?,0,'PLN')""",
        (now,),
    )
    db.execute(
        """INSERT INTO order_items(
             id,order_id,product_id,sku,qty,unit_net_price,unit_gross_price,currency,created_at
           ) VALUES(1,1,1,'CH011-BB-128162',1,10,12.3,'PLN',?)""",
        (now,),
    )
    db.commit()
    db.close()

    with order_view_db.session_transaction() as session:
        session["admin_authenticated"] = True
        session["csrf_token"] = "test"
    response = order_view_db.get("/orders/1")

    assert response.status_code == 200
    assert ("Brak towaru" in response.get_data(as_text=True)) is shows_shortage


def test_shared_stock_goes_to_earlier_order_first(order_view_db):
    db = backend.conn()
    now = backend.now_iso()
    db.execute(
        "INSERT INTO products(id,sku,model,name,created_at) VALUES(1,?,?,?,?)",
        ("CH100-BB-128150", "Brink", "Brink", now),
    )
    db.execute("INSERT INTO stock(product_id,qty) VALUES(1,20)")
    for order_id, qty, status in ((167, 8, "confirmed"), (168, 13, "new")):
        db.execute(
            """INSERT INTO orders(id,order_no,customer_name,status,created_at,warehouse_issued,currency)
               VALUES(?,?,?,?,?,0,'PLN')""",
            (order_id, f"ZAM-{order_id}", "Klient", status, now),
        )
        db.execute(
            """INSERT INTO order_items(
                 id,order_id,product_id,sku,qty,unit_net_price,unit_gross_price,currency,created_at
               ) VALUES(?,?,1,'CH100-BB-128150',?,10,12.3,'PLN',?)""",
            (order_id, order_id, qty, now),
        )
    db.commit()
    db.close()

    with order_view_db.session_transaction() as session:
        session["admin_authenticated"] = True
        session["csrf_token"] = "test"
    first = order_view_db.get("/orders/167").get_data(as_text=True)
    second = order_view_db.get("/orders/168").get_data(as_text=True)
    assert "Brak towaru" not in first
    assert "Brak towaru" in second

    listing = order_view_db.get("/orders").get_data(as_text=True)
    first_row = listing[listing.rfind("<tr", 0, listing.index("ZAM-167")):listing.index("ZAM-167")]
    second_row = listing[listing.rfind("<tr", 0, listing.index("ZAM-168")):listing.index("ZAM-168")]
    assert "background:#ffe7e7" not in first_row
    assert "background:#ffe7e7" in second_row
