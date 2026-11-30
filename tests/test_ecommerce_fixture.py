from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'scripts' / 'make_ecommerce_fixture.py'


class EcommerceFixtureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def make(self, name, orders=1000, customers=100):
        path = self.root / name
        result = subprocess.run(
            [sys.executable, str(SCRIPT), str(path), '--orders', str(orders), '--customers', str(customers)],
            capture_output=True, text=True, encoding='utf-8', timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return path, json.loads(result.stdout)

    def test_fixture_has_deterministic_ecommerce_rows_and_summary(self):
        path, summary = self.make('shop.sqlite')
        self.assertEqual(summary['orders'], 1000)
        self.assertEqual(summary['customers'], 100)
        self.assertEqual(summary['total_rows'], 1100)
        self.assertEqual(len(summary['sha256']), 64)
        with closing(sqlite3.connect(path)) as con:
            self.assertEqual(con.execute('SELECT count(*) FROM customers').fetchone()[0], 100)
            self.assertEqual(con.execute('SELECT count(*) FROM orders').fetchone()[0], 1000)
            self.assertEqual(con.execute('SELECT customer_id, total_cents, status FROM orders WHERE id=1').fetchone(),
                             (1, 500, 'paid'))
            self.assertEqual(con.execute('PRAGMA integrity_check').fetchone()[0], 'ok')

    def test_repeated_generation_is_byte_reproducible(self):
        first, _ = self.make('first.sqlite')
        second, _ = self.make('second.sqlite')
        self.assertEqual(hashlib.sha256(first.read_bytes()).hexdigest(),
                         hashlib.sha256(second.read_bytes()).hexdigest())

    def test_existing_output_is_refused(self):
        path, _ = self.make('existing.sqlite', orders=10, customers=2)
        before = path.read_bytes()
        result = subprocess.run([sys.executable, str(SCRIPT), str(path)], capture_output=True, text=True, timeout=30)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(path.read_bytes(), before)

    def test_default_is_one_million_orders(self):
        source = SCRIPT.read_text(encoding='utf-8')
        self.assertIn('DEFAULT_ORDERS = 1_000_000', source)


if __name__ == '__main__':
    unittest.main()
