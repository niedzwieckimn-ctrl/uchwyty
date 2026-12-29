"""Read-only review of inventory observations and approved stock changes."""

import csv
import hashlib
import io
import json

from stock_availability import display_reserved_quantities


def missing_products(db, session_id):
    """Return uncounted active SKUs. Display units are already included in qty."""
    has_orders = db.execute("""
        SELECT 1 FROM sqlite_master WHERE type IN ('table', 'view')
          AND name IN ('orders', 'order_items') LIMIT 1
    """).fetchone()
    # Only databases with no order schema can safely skip the reservation lookup.
    displays = display_reserved_quantities(db) if has_orders else {}
    rows = db.execute("""
        SELECT p.id, p.sku, p.model, p.name, s.qty
        FROM products p JOIN stock s ON s.product_id=p.id
        WHERE COALESCE(p.archived, 0)=0 AND s.qty>0
          AND NOT EXISTS (
              SELECT 1 FROM internal_inventory_count_items i
              WHERE i.session_id=? AND i.product_id=p.id AND i.status<>'SUPERSEDED'
          )
        ORDER BY p.sku, p.id
    """, (session_id,))
    return [
        dict(product_id=pid, sku=sku or '', model=model or '', name=name or '',
             qty=qty, display_qty=displays.get(pid, 0))
        for pid, sku, model, name, qty in rows
    ]


def review_id(session_id, products):
    """Bind the explicit partial close to the omissions actually shown to the operator."""
    content = json.dumps([session_id, products], sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(content.encode('utf-8')).hexdigest()


def _excel_text(value):
    text = str(value or '')
    if text.lstrip().startswith(('=', '+', '-', '@')) or text.startswith(('\t', '\r', '\n')):
        return "'" + text
    return text


def changes_csv(db, session_id):
    """Export all applied changes, even when a later recount superseded the observation."""
    output = io.StringIO(newline='')
    writer = csv.writer(output, delimiter=';')
    writer.writerow(('Data korekty', 'SKU', 'Model', 'Nazwa', 'Stan przed (szt.)',
                     'Stan po (szt.)', 'Zmiana (szt.)', 'ID remanentu'))
    rows = db.execute("""
        SELECT i.adjusted_at, COALESCE(p.sku, 'ID ' || i.product_id), p.model, p.name,
               i.expected_quantity, i.counted_quantity
        FROM internal_inventory_count_items i LEFT JOIN products p ON p.id=i.product_id
        WHERE i.session_id=? AND i.adjusted_at IS NOT NULL AND i.adjusted_at<>''
          AND i.expected_quantity<>i.counted_quantity
        ORDER BY i.adjusted_at, i.item_id
    """, (session_id,))
    for when, sku, model, name, before, after in rows:
        writer.writerow((_excel_text(when), _excel_text(sku), _excel_text(model),
                         _excel_text(name), before, after, after - before, _excel_text(session_id)))
    return output.getvalue().encode('utf-8-sig')
