import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

try:
    from planbench_sqlite.lab import run_lab, validate_lab_config, write_lab_suite
    from planbench_sqlite.watchdog import _decode_lab_report, _valid_lab_report, run_lab_hard
except ImportError:
    run_lab = validate_lab_config = write_lab_suite = run_lab_hard = _decode_lab_report = _valid_lab_report = None


class LabEngineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = self.root / 'shop.sqlite'
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute('CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_id INTEGER NOT NULL, total_cents INTEGER NOT NULL)')
            con.executemany('INSERT INTO orders VALUES (?,?,?)', ((i, i % 7, 100 + i) for i in range(1, 101)))
        self.config = {
            'schema_version': 1,
            'title': 'Index recipe lab',
            'database': self.db.name,
            'sql': 'SELECT id, total_cents FROM orders WHERE customer_id = ? ORDER BY id',
            'parameters': [3],
            'comparison': 'ordered',
            'indexes': [
                {'name': 'orders_customer', 'table': 'orders', 'columns': ['customer_id']},
                {'name': 'orders_customer_total', 'table': 'orders', 'columns': ['customer_id', 'total_cents']},
            ],
        }

    def test_every_recipe_has_an_isolated_arm_and_source_is_unchanged(self):
        self.assertTrue(callable(run_lab), 'run_lab must be implemented')
        report = run_lab(self.config, base_dir=self.root)
        self.assertEqual(report['kind'], 'lab')
        self.assertEqual(report['status'], 'equivalent')
        self.assertEqual(report['counts'], {'total': 2, 'equivalent': 2, 'different': 0, 'inconclusive': 0})
        self.assertEqual([arm['id'] for arm in report['arms']], ['baseline', 'index-01', 'index-02'])
        self.assertEqual(report['arms'][0]['status'], 'baseline')
        self.assertEqual([arm['status'] for arm in report['arms'][1:]], ['equivalent', 'equivalent'])
        self.assertEqual(report['parameter_count'], 1)
        self.assertNotIn('parameters', report)
        with closing(sqlite3.connect(self.db)) as con:
            names = {row[0] for row in con.execute("SELECT name FROM sqlite_schema WHERE type='index'")}
        self.assertNotIn('orders_customer', names)
        self.assertNotIn('orders_customer_total', names)

    def test_identical_index_names_on_different_recipes_prove_fresh_clones(self):
        self.config['indexes'] = [self.config['indexes'][0], self.config['indexes'][0]]
        report = run_lab(self.config, base_dir=self.root)
        self.assertEqual(report['status'], 'equivalent')
        self.assertEqual([arm['status'] for arm in report['arms'][1:]], ['equivalent', 'equivalent'])

    def test_unordered_limit_can_produce_a_real_different_outcome(self):
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute('DELETE FROM orders')
            con.executemany('INSERT INTO orders VALUES (?,?,?)', [(1, 1, 30), (2, 1, 10), (3, 1, 20)])
        self.config['sql'] = 'SELECT total_cents FROM orders LIMIT 1'
        self.config['parameters'] = []
        self.config['comparison'] = 'multiset'
        self.config['indexes'] = [{'name': 'orders_total', 'table': 'orders', 'columns': ['total_cents']}]
        report = run_lab(self.config, base_dir=self.root)
        self.assertEqual(report['status'], 'different')
        self.assertEqual(report['arms'][1]['status'], 'different')
        self.assertEqual(report['arms'][1]['difference']['missing_rows'], 1)
        self.assertEqual(report['arms'][1]['difference']['extra_rows'], 1)

    def test_invalid_recipe_is_accounted_and_takes_worst_outcome_precedence(self):
        self.config['indexes'].append({'name': 'bad', 'table': 'missing', 'columns': ['id']})
        report = run_lab(self.config, base_dir=self.root)
        self.assertEqual(report['status'], 'inconclusive')
        self.assertEqual(report['counts'], {'total': 3, 'equivalent': 2, 'different': 0, 'inconclusive': 1})
        bad = report['arms'][-1]
        self.assertEqual(bad['id'], 'index-03')
        self.assertEqual(bad['execution'], 'blocked')
        self.assertEqual(bad['status'], 'inconclusive')
        self.assertIn('existing ordinary user table', bad['arm']['error'])

    def test_malformed_recipe_is_accounted_without_discarding_other_arms(self):
        self.config['indexes'].insert(0, {'name': 'bad'})
        report = run_lab(self.config, base_dir=self.root)
        self.assertEqual(report['status'], 'inconclusive')
        self.assertEqual(report['counts']['total'], 3)
        self.assertEqual(report['arms'][1]['execution'], 'blocked')
        self.assertEqual(report['arms'][2]['status'], 'equivalent')
        self.assertEqual(report['arms'][3]['status'], 'equivalent')

    def test_late_clone_failure_preserves_completed_candidates_and_valid_evidence(self):
        from planbench_sqlite import lab as lab_module

        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute('DELETE FROM orders')
            con.executemany('INSERT INTO orders VALUES (?,?,?)', [(1, 1, 30), (2, 1, 10), (3, 1, 20)])
        self.config['sql'] = 'SELECT total_cents FROM orders LIMIT 1'
        self.config['parameters'] = []
        self.config['comparison'] = 'multiset'
        self.config['indexes'] = [
            {'name': 'orders_total', 'table': 'orders', 'columns': ['total_cents']},
            {'name': 'orders_customer', 'table': 'orders', 'columns': ['customer_id']},
            {'name': 'orders_customer_total', 'table': 'orders', 'columns': ['customer_id', 'total_cents']},
        ]
        real_backup = lab_module._backup
        calls = []

        def fail_fourth_backup(source, destination, limits):
            calls.append(1)
            if len(calls) == 4:
                raise sqlite3.OperationalError('injected late clone failure')
            return real_backup(source, destination, limits)

        with patch.object(lab_module, '_backup', side_effect=fail_fourth_backup):
            report = run_lab(self.config, base_dir=self.root)
        self.assertEqual(len(calls), 4)
        self.assertEqual(report['arms'][0]['execution'], 'complete')
        self.assertEqual(report['arms'][1]['status'], 'different')
        self.assertIsNotNone(report['arms'][1]['difference'])
        self.assertEqual([arm['execution'] for arm in report['arms'][2:]], ['blocked', 'blocked'])
        self.assertEqual([arm['status'] for arm in report['arms'][2:]], ['inconclusive', 'inconclusive'])
        self.assertTrue(all(arm['difference'] is None for arm in report['arms'][2:]))
        self.assertEqual(report['counts'], {'total': 3, 'equivalent': 0, 'different': 1, 'inconclusive': 2})
        self.assertTrue(_valid_lab_report(report))
        self.assertEqual(_decode_lab_report(json.dumps(report).encode('utf-8')), report)

    def test_recipe_ceiling_is_32(self):
        self.assertTrue(callable(validate_lab_config), 'validate_lab_config must be implemented')
        self.config['indexes'] = [
            {'name': 'idx_' + str(i), 'table': 'orders', 'columns': ['customer_id']}
            for i in range(32)
        ]
        normalized = validate_lab_config(self.config)
        self.assertEqual(len(normalized['indexes']), 32)
        self.config['indexes'].append({'name': 'idx_32', 'table': 'orders', 'columns': ['customer_id']})
        with self.assertRaisesRegex(ValueError, 'at most 32'):
            validate_lab_config(self.config)

    def test_exact_typed_comparison_retains_integer_real_text_and_blob_distinctions(self):
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute('DROP TABLE orders')
            con.execute('CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_id INTEGER, total_cents)')
            con.executemany('INSERT INTO orders VALUES (?,?,?)', [(1, 1, 1), (2, 1, 1.0), (3, 1, '1'), (4, 1, b'1')])
        self.config['sql'] = 'SELECT total_cents FROM orders WHERE customer_id = ?'
        self.config['parameters'] = [1]
        self.config['indexes'] = [{'name': 'orders_customer', 'table': 'orders', 'columns': ['customer_id']}]
        report = run_lab(self.config, base_dir=self.root)
        self.assertEqual(report['status'], 'equivalent')
        self.assertEqual(report['arms'][0]['arm']['row_count'], 4)
        self.assertEqual(report['arms'][1]['arm']['row_count'], 4)

    def test_zero_recipes_still_requires_a_complete_baseline(self):
        self.config['indexes'] = []
        self.config['database'] = 'missing.sqlite'
        report = run_lab(self.config, base_dir=self.root)
        self.assertEqual(report['status'], 'inconclusive')
        self.assertEqual(report['counts']['total'], 0)
        self.assertEqual(len(report['arms']), 1)

    def test_report_is_json_serializable_and_contains_no_parameter_values(self):
        report = run_lab(self.config, base_dir=self.root)
        text = json.dumps(report, allow_nan=False)
        self.assertNotIn('"parameters"', text)
        self.assertIn('typed-rows/v1', text)

    def test_hard_watchdog_returns_a_complete_lab_ledger(self):
        self.assertTrue(callable(run_lab_hard), 'run_lab_hard must be implemented')
        report = run_lab_hard(self.config, base_dir=self.root, timeout_seconds=5.0)
        self.assertEqual(report['status'], 'equivalent')
        self.assertEqual(report['counts']['total'], 2)
        self.assertEqual(len(report['arms']), 3)

    def test_hard_watchdog_timeout_still_accounts_for_every_candidate(self):
        sql = ('WITH RECURSIVE cnt(x) AS (VALUES(1) UNION ALL '
               'SELECT x+1 FROM cnt WHERE x < 1000000000000) SELECT sum(x) FROM cnt')
        self.config['sql'] = sql
        self.config['parameters'] = []
        self.config['limits'] = {'timeout_seconds': 10.0, 'max_progress_calls': 50_000_000}
        report = run_lab_hard(self.config, base_dir=self.root, timeout_seconds=0.3)
        self.assertEqual(report['status'], 'inconclusive')
        self.assertEqual(report['counts'], {'total': 2, 'equivalent': 0, 'different': 0, 'inconclusive': 2})
        self.assertEqual([arm['id'] for arm in report['arms']], ['baseline', 'index-01', 'index-02'])
        self.assertTrue(all(arm['status'] == 'inconclusive' for arm in report['arms'][1:]))

    def test_lab_ipc_rejects_completed_evidence_without_snapshot(self):
        report = run_lab(self.config, base_dir=self.root)
        report['source']['snapshot_bytes'] = None
        with self.assertRaisesRegex(ValueError, 'malformed worker lab report'):
            _decode_lab_report(json.dumps(report).encode('utf-8'))

    def test_lab_ipc_rejects_complete_arm_with_invalid_recipe(self):
        report = run_lab(self.config, base_dir=self.root)
        report['arms'][1]['recipe'] = {'name': 'incomplete'}
        with self.assertRaisesRegex(ValueError, 'malformed worker lab report'):
            _decode_lab_report(json.dumps(report).encode('utf-8'))

    def test_reusable_suite_contains_one_standard_case_per_recipe(self):
        self.assertTrue(callable(write_lab_suite), 'write_lab_suite must be implemented')
        target = self.root / 'generated'
        report = run_lab(self.config, base_dir=self.root)
        manifest = write_lab_suite(self.config, report, target, base_dir=self.root)
        self.assertEqual(manifest.name, 'lab-suite.json')
        suite = json.loads(manifest.read_text(encoding='utf-8'))
        self.assertEqual([item['id'] for item in suite['cases']], ['index-01', 'index-02'])
        for item in suite['cases']:
            case = json.loads((target / item['case']).read_text(encoding='utf-8'))
            self.assertEqual(case['schema_version'], 1)
            self.assertEqual(case['baseline']['sql'], self.config['sql'])
            self.assertEqual(case['candidate']['sql'], self.config['sql'])
            self.assertEqual(len(case['candidate']['indexes']), 1)
            # The suite records a path that must resolve to the same database from the
            # case file's directory. It is normally relative, but `os.path.relpath`
            # cannot cross Windows drives, so an absolute path is a legitimate fallback.
            # realpath normalises both sides symmetrically, including macOS /var ->
            # /private/var symlinks, so the comparison tests identity rather than spelling.
            recorded = Path(case['database'])
            candidate = recorded if recorded.is_absolute() else target / recorded
            self.assertEqual(os.path.realpath(candidate), os.path.realpath(self.db))

    def test_reusable_suite_refuses_existing_directory(self):
        target = self.root / 'generated'
        target.mkdir()
        with self.assertRaises(FileExistsError):
            write_lab_suite(self.config, run_lab(self.config, base_dir=self.root), target, base_dir=self.root)


if __name__ == '__main__':
    unittest.main()
