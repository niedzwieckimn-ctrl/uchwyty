import csv
import io
import sqlite3
import unittest
from pathlib import Path

from inventory_count_review import changes_csv, missing_products


class InventoryCountReviewTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE products(id INTEGER PRIMARY KEY, sku TEXT, model TEXT, name TEXT, archived INTEGER);
            CREATE TABLE stock(product_id INTEGER PRIMARY KEY, qty INTEGER);
            INSERT INTO products VALUES (1,'Z','Brink','Czarny',0), (2,'A',NULL,'Biały',0),
                (3,'B',NULL,NULL,1), (4,'C',NULL,NULL,0), (5,'D',NULL,NULL,0);
            INSERT INTO stock VALUES (1,5),(2,2),(3,7),(4,0),(5,-1);
        """)
        migration = Path(__file__).parent / 'migrations' / 'warehouse_operations.sql'
        self.db.executescript(migration.read_text(encoding='utf-8'))

    def observe(self, pid, status, before, after, when=None, session='s'):
        self.db.execute("""
            INSERT INTO internal_inventory_count_items
                (session_id,product_id,expected_quantity,counted_quantity,difference,
                 stock_version,status,created_by,created_at,adjusted_at)
            VALUES (?,?,?,?,?,0,?,'owner','2026-12-24',?)
        """, (session, pid, before, after, after-before, status, when))

    def test_only_current_observations_in_this_session_exclude_products(self):
        self.observe(1, 'SUPERSEDED', 5, 1)
        self.observe(2, 'MATCHED', 2, 2, session='other')
        self.assertEqual([p['sku'] for p in missing_products(self.db, 's')], ['A', 'Z'])
        self.observe(1, 'PENDING_ADJUSTMENT', 5, 0)
        self.observe(2, 'COUNT_ONLY', 2, 0)
        self.assertEqual(missing_products(self.db, 's'), [])

    def test_display_units_are_a_subset_of_owned_stock(self):
        self.db.executescript("""
            CREATE TABLE orders(id INTEGER, order_type TEXT, status TEXT, warehouse_issued INTEGER);
            CREATE TABLE order_items(order_id INTEGER, product_id INTEGER, qty INTEGER);
            INSERT INTO orders VALUES (1,'display_stand','new',0),(2,'sale','new',0),
                (3,'display_stand','new',1),(4,'display_stand','cancelled',0);
            INSERT INTO order_items VALUES (1,1,2),(2,1,3),(3,1,4),(4,1,5),(1,2,2);
            PRAGMA query_only=ON;
        """)
        items = missing_products(self.db, 's')
        self.assertEqual(items[0]['display_qty'], items[0]['qty'])
        self.assertEqual(items[1], dict(product_id=1, sku='Z', model='Brink', name='Czarny',
                                       qty=5, display_qty=2))

    def test_incomplete_order_schema_is_not_treated_as_no_reservations(self):
        self.db.execute('CREATE TABLE orders(id INTEGER)')
        with self.assertRaises(sqlite3.OperationalError):
            missing_products(self.db, 's')

    def test_csv_keeps_applied_changes_after_recount_and_escapes_excel_text(self):
        self.db.execute('UPDATE products SET sku=?, model=?, name=? WHERE id=1',
                        ('=1+2', ' @test', 'Żółty; "A"'))
        self.observe(1, 'SUPERSEDED', 5, 0, '2026-12-24T08:00:00')
        self.observe(1, 'ADJUSTED', 0, 3, '2026-12-24T09:00:00')
        self.observe(2, 'COUNT_ONLY', 2, 0)
        self.observe(2, 'ADJUSTED', 2, 1, '2026-12-24T07:00:00', session='other')
        self.db.execute('PRAGMA query_only=ON')
        report = changes_csv(self.db, 's')
        self.assertTrue(report.startswith(b'\xef\xbb\xbf'))
        header, first, second = csv.reader(io.StringIO(report.decode('utf-8-sig')), delimiter=';')
        self.assertEqual(len(header), 8)
        self.assertEqual(first, ['2026-12-24T08:00:00', "'=1+2", "' @test", 'Żółty; "A"',
                                 '5', '0', '-5', 's'])
        self.assertEqual(second[4:], ['0', '3', '3', 's'])
        self.assertEqual(changes_csv(self.db, 'none').count(b'\r\n'), 1)
