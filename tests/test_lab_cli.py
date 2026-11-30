from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


class LabCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = self.root / 'shop.sqlite'
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute('CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_id INTEGER NOT NULL, total_cents INTEGER NOT NULL)')
            con.executemany('INSERT INTO orders VALUES (?,?,?)', ((i, i % 7, 100 + i) for i in range(1, 101)))
        self.sql = 'SELECT id, total_cents FROM orders WHERE customer_id = ? ORDER BY id'
        self.recipes = [
            {'name': 'orders_customer', 'table': 'orders', 'columns': ['customer_id']},
            {'name': 'orders_customer_total', 'table': 'orders', 'columns': ['customer_id', 'total_cents']},
        ]

    def invoke(self, *args):
        result = subprocess.run(
            [sys.executable, '-m', 'planbench_sqlite', *map(str, args)],
            env=dict(os.environ, PYTHONUTF8='1'), capture_output=True, text=True,
            encoding='utf-8', timeout=30,
        )
        self.assertNotIn('Traceback', result.stderr)
        return result

    def lab_args(self, *extra):
        args = ['lab', self.db, self.sql, '--param', '3', '--comparison', 'ordered']
        for recipe in self.recipes:
            args.extend(['--index', json.dumps(recipe)])
        return args + list(extra)

    def test_lab_writes_reports_and_reusable_suite(self):
        output = self.root / 'lab.json'
        html = self.root / 'lab.html'
        cases = self.root / 'generated'
        result = self.invoke(*self.lab_args('--json', output, '--html', html, '--cases-dir', cases))
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(output.read_text(encoding='utf-8'))
        self.assertEqual(report['kind'], 'lab')
        self.assertEqual(report['status'], 'equivalent')
        self.assertEqual(report['counts']['total'], 2)
        self.assertEqual([arm['id'] for arm in report['arms']], ['baseline', 'index-01', 'index-02'])
        page = html.read_text(encoding='utf-8')
        self.assertIn('index-01', page)
        self.assertIn('index-02', page)
        self.assertIn('No timing-based winner', page)
        self.assertNotIn('<script', page.lower())
        suite_result = self.invoke('suite', cases / 'lab-suite.json')
        self.assertEqual(suite_result.returncode, 0, suite_result.stderr)
        with closing(sqlite3.connect(self.db)) as con:
            names = {row[0] for row in con.execute("SELECT name FROM sqlite_schema WHERE type='index'")}
        self.assertNotIn('orders_customer', names)

    def test_lab_different_uses_exit_one(self):
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute('DELETE FROM orders')
            con.executemany('INSERT INTO orders VALUES (?,?,?)', [(1, 1, 30), (2, 1, 10), (3, 1, 20)])
        output = self.root / 'different.json'
        result = self.invoke('lab', self.db, 'SELECT total_cents FROM orders LIMIT 1',
                             '--comparison', 'multiset', '--index', json.dumps({'name': 'orders_total', 'table': 'orders', 'columns': ['total_cents']}),
                             '--json', output)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(json.loads(output.read_text(encoding='utf-8'))['status'], 'different')

    def test_invalid_recipe_is_accounted_and_uses_exit_two(self):
        output = self.root / 'invalid.json'
        cases = self.root / 'invalid-cases'
        result = self.invoke(*self.lab_args('--index', json.dumps({'name': 'bad', 'table': 'missing', 'columns': ['id']}),
                                           '--json', output, '--cases-dir', cases))
        self.assertEqual(result.returncode, 2, result.stderr)
        report = json.loads(output.read_text(encoding='utf-8'))
        self.assertEqual(report['counts'], {'total': 3, 'equivalent': 2, 'different': 0, 'inconclusive': 1})
        self.assertEqual(report['arms'][-1]['execution'], 'blocked')
        suite_result = self.invoke('suite', cases / 'lab-suite.json')
        self.assertEqual(suite_result.returncode, 2, suite_result.stderr)

    def test_malformed_recipe_json_is_accounted_without_traceback(self):
        output = self.root / 'malformed.json'
        result = self.invoke(*self.lab_args('--index', '{not-json', '--json', output))
        self.assertEqual(result.returncode, 2, result.stderr)
        report = json.loads(output.read_text(encoding='utf-8'))
        self.assertEqual(report['counts']['total'], 3)
        self.assertEqual(report['arms'][-1]['status'], 'inconclusive')

    def test_nonfinite_recipe_json_is_accounted_without_traceback(self):
        output = self.root / 'nonfinite.json'
        result = self.invoke(*self.lab_args('--index', 'NaN', '--json', output))
        self.assertEqual(result.returncode, 2, result.stderr)
        report = json.loads(output.read_text(encoding='utf-8'))
        self.assertEqual(report['counts']['total'], 3)
        self.assertEqual(report['arms'][-1]['status'], 'inconclusive')

    def test_5000_digit_recipe_integer_is_accounted_without_traceback(self):
        output = self.root / 'huge-integer.json'
        html = self.root / 'huge-integer.html'
        recipe = '{"name":"bad","table":"orders","columns":["customer_id"],"extra":' + ('1' * 5000) + '}'
        with patch.dict(os.environ, {'PYTHONINTMAXSTRDIGITS': '4300'}):
            result = self.invoke(*self.lab_args('--index', recipe, '--json', output, '--html', html))
        self.assertEqual(result.returncode, 2, result.stderr)
        report = json.loads(output.read_text(encoding='utf-8'))
        self.assertEqual(report['counts'], {'total': 3, 'equivalent': 2, 'different': 0, 'inconclusive': 1})
        self.assertEqual([arm['status'] for arm in report['arms'][1:]], ['equivalent', 'equivalent', 'inconclusive'])
        self.assertEqual(report['arms'][-1]['execution'], 'blocked')
        self.assertIsNone(report['arms'][-1]['recipe'])
        self.assertIn('index-03', html.read_text(encoding='utf-8'))

    def test_lone_surrogate_recipe_is_accounted_without_losing_other_evidence(self):
        output = self.root / 'surrogate.json'
        html = self.root / 'surrogate.html'
        recipe = '{"name":"\\ud800","table":"orders","columns":["customer_id"]}'
        result = self.invoke(*self.lab_args('--index', recipe, '--json', output, '--html', html))
        self.assertEqual(result.returncode, 2, result.stderr)
        report = json.loads(output.read_text(encoding='utf-8'))
        self.assertEqual(report['counts'], {'total': 3, 'equivalent': 2, 'different': 0, 'inconclusive': 1})
        self.assertEqual([arm['execution'] for arm in report['arms']], ['complete', 'complete', 'complete', 'blocked'])
        self.assertIsNone(report['arms'][-1]['recipe'])
        self.assertEqual(report['arms'][-1]['arm']['error'], 'Invalid index recipe (ValueError)')
        self.assertIn('index-03', html.read_text(encoding='utf-8'))

    def test_duplicate_recipe_keys_are_rejected_deterministically(self):
        output = self.root / 'duplicate.json'
        recipe = '{"name":"first","name":"orders_customer","table":"orders","columns":["customer_id"]}'
        result = self.invoke(*self.lab_args('--index', recipe, '--json', output))
        self.assertEqual(result.returncode, 2, result.stderr)
        report = json.loads(output.read_text(encoding='utf-8'))
        self.assertEqual(report['counts'], {'total': 3, 'equivalent': 2, 'different': 0, 'inconclusive': 1})
        self.assertEqual(report['arms'][-1]['execution'], 'blocked')
        self.assertIsNone(report['arms'][-1]['recipe'])

    def test_more_than_32_recipes_is_rejected(self):
        args = ['lab', self.db, 'SELECT 1']
        for index in range(33):
            args.extend(['--index', json.dumps({'name': 'idx_' + str(index), 'table': 'orders', 'columns': ['customer_id']})])
        result = self.invoke(*args)
        self.assertEqual(result.returncode, 2)
        self.assertIn('Input or output failed', result.stderr)

    def test_lab_exposes_progress_budget_override(self):
        output = self.root / 'budget.json'
        result = self.invoke(*self.lab_args('--max-progress-calls', 1, '--json', output))
        self.assertEqual(result.returncode, 2, result.stderr)
        report = json.loads(output.read_text(encoding='utf-8'))
        self.assertEqual(report['limits']['max_progress_calls'], 1)
        self.assertEqual(report['status'], 'inconclusive')

    def test_lab_refuses_to_overwrite_source_database_even_with_force(self):
        before = self.db.read_bytes()
        result = self.invoke(*self.lab_args('--json', self.db, '--force'))
        self.assertEqual(result.returncode, 2)
        self.assertIn('overwrite an input', result.stderr)
        self.assertEqual(self.db.read_bytes(), before)


if __name__ == '__main__':
    unittest.main()
