import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

try:
    from planbench_sqlite import cli, watchdog
except ImportError:
    cli = watchdog = None
main = cli.main if cli else None


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = self.root / 'source.sqlite'
        with closing(sqlite3.connect(self.db)) as con, con:
            con.executescript('CREATE TABLE t(x); INSERT INTO t VALUES (1),(2);')
        self.case = self.root / 'case.json'
        self.config = {'schema_version': 1, 'database': self.db.name, 'baseline': {'sql': 'SELECT x FROM t'}, 'candidate': {'sql': 'SELECT x FROM t'}}
        self.save_case()

    def save_case(self):
        self.case.write_text(json.dumps(self.config), encoding='utf-8')

    def invoke(self, *args):
        self.assertTrue(callable(main), 'CLI main must be implemented')
        env = dict(os.environ, PYTHONUTF8='1')
        result = subprocess.run([sys.executable, '-m', 'planbench_sqlite', *map(str, args)], capture_output=True, text=True, encoding='utf-8', env=env, timeout=30)
        self.assertNotIn('Traceback', result.stderr)
        return result

    def test_real_cli_json_and_html(self):
        output, html = self.root / 'report.json', self.root / 'report.html'
        r = self.invoke('compare', self.case, '--json', output, '--html', html)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(output.read_text())['status'], 'equivalent')
        self.assertIn('Same rows.', html.read_text(encoding='utf-8'))

    def test_different_and_inconclusive_exit_codes(self):
        self.config['candidate']['sql'] = 'SELECT 3 AS x'
        self.save_case()
        self.assertEqual(self.invoke('compare', self.case).returncode, 1)
        self.config['candidate']['sql'] = 'DELETE FROM t'
        self.save_case()
        self.assertEqual(self.invoke('compare', self.case).returncode, 2)

    def test_input_database_case_and_sidecar_protection_with_force(self):
        for target in [self.db, self.case, Path(str(self.db) + '-wal'), Path(str(self.db) + '-shm')]:
            with self.subTest(target=target):
                before = self.db.read_bytes()
                r = self.invoke('compare', self.case, '--json', target, '--force')
                self.assertEqual(r.returncode, 2)
                self.assertEqual(self.db.read_bytes(), before)
                self.assertEqual(json.loads(self.case.read_text()), self.config)

    def test_output_aliases_rejected(self):
        out = self.root / 'same.out'
        self.assertEqual(self.invoke('compare', self.case, '--json', out, '--html', out).returncode, 2)
        self.assertFalse(out.exists())

    def test_existing_output_refused_then_explicit_force(self):
        out = self.root / 'report.json'
        out.write_text('original', encoding='utf-8')
        self.assertEqual(self.invoke('compare', self.case, '--json', out).returncode, 2)
        self.assertEqual(out.read_text(), 'original')
        self.assertEqual(self.invoke('compare', self.case, '--json', out, '--force').returncode, 0)

    def test_hardlink_to_source_refused(self):
        alias = self.root / 'alias.json'
        try:
            os.link(self.db, alias)
        except OSError:
            self.skipTest('Hard links unavailable')
        before = hashlib.sha256(self.db.read_bytes()).hexdigest()
        self.assertEqual(self.invoke('compare', self.case, '--json', alias, '--force').returncode, 2)
        self.assertEqual(hashlib.sha256(self.db.read_bytes()).hexdigest(), before)

    def test_bad_json_and_unknown_config_do_not_traceback(self):
        for body in ['{', '{"schema_version":1,"schema_version":1}', '{"x":NaN}', '[]', '"text"']:
            self.case.write_text(body, encoding='utf-8')
            self.assertEqual(self.invoke('compare', self.case).returncode, 2)

    def test_deterministic_demo_three_states_and_overwrite_refusal(self):
        out = self.root / 'demo'
        r = self.invoke('demo', '--out', out)
        self.assertEqual(r.returncode, 0, r.stderr)
        report = json.loads((out / 'report.json').read_text(encoding='utf-8'))
        self.assertEqual(report['status'], 'equivalent')
        self.assertIn('orders_customer', ' '.join(row['detail'] for row in report['candidate']['plan']))
        self.assertEqual(self.invoke('compare', out / 'different.json').returncode, 1)
        self.assertEqual(self.invoke('compare', out / 'limited.json').returncode, 2)
        self.assertEqual(self.invoke('demo', '--out', out).returncode, 2)

    def test_demo_generates_lab_reports_and_reusable_suite(self):
        out = self.root / 'lab-demo'
        r = self.invoke('demo', '--out', out)
        self.assertEqual(r.returncode, 0, r.stderr)
        report = json.loads((out / 'lab.json').read_text(encoding='utf-8'))
        self.assertEqual(report['kind'], 'lab')
        self.assertEqual(report['status'], 'equivalent')
        self.assertEqual(report['counts']['total'], 2)
        self.assertTrue((out / 'lab.html').is_file())
        self.assertTrue((out / 'lab-cases' / 'lab-suite.json').is_file())
        suite = self.invoke('suite', out / 'lab-cases' / 'lab-suite.json')
        self.assertEqual(suite.returncode, 0, suite.stderr)

    def test_compare_uses_hard_watchdog_with_case_timeout(self):
        self.assertIsNotNone(cli)
        self.assertIsNotNone(watchdog)
        with patch.object(cli, 'run_experiment_hard', wraps=watchdog.run_experiment_hard) as hard_run:
            with redirect_stdout(StringIO()):
                result = cli.main(['compare', str(self.case)])
        self.assertEqual(result, 0)
        self.assertEqual(hard_run.call_args.kwargs['timeout_seconds'], 5.0)

    def test_real_cli_native_sqlite_timeout_returns_limit_evidence(self):
        self.config['baseline'] = {
            'sql': ('WITH RECURSIVE cnt(x) AS (VALUES(1) UNION ALL '
                    'SELECT x+1 FROM cnt WHERE x < 1000000000000) SELECT sum(x) FROM cnt')
        }
        self.config['candidate'] = {'sql': self.config['baseline']['sql']}
        self.config['limits'] = {'timeout_seconds': 0.75, 'max_progress_calls': 50_000_000}
        self.save_case()
        output = self.root / 'timeout.json'
        started = time.monotonic()
        result = self.invoke('compare', self.case, '--json', output)
        self.assertLess(time.monotonic() - started, 5.0)
        self.assertEqual(result.returncode, 2, result.stderr)
        report = json.loads(output.read_text(encoding='utf-8'))
        self.assertEqual(report['status'], 'inconclusive')
        self.assertEqual(report['baseline']['status'], 'limit')
        self.assertEqual(report['candidate']['status'], 'limit')
        self.assertIsNone(report['baseline']['result_sha256'])
        self.assertIsNone(report['candidate']['result_sha256'])
        self.assertIsNone(report['difference'])
        self.assertFalse(report['equality']['comparable'])
        self.assertIn('Hard worker deadline exceeded', report['equality']['reason'])

    def test_rollback_error_reports_retained_recovery_paths(self):
        from planbench_sqlite.outputs import PublicationRollbackError

        backup = self.root / 'report.planbench-recovery-test.bak'
        error = PublicationRollbackError([backup])
        stdout, stderr = StringIO(), StringIO()
        with patch.object(cli, 'write_outputs', side_effect=error), \
                redirect_stdout(stdout), redirect_stderr(stderr):
            result = cli.main(['compare', str(self.case), '--json', str(self.root / 'report.json')])
        self.assertEqual(result, 2)
        self.assertIn('rollback', stderr.getvalue().lower())
        self.assertIn(str(backup), stderr.getvalue())

    def test_version_and_missing_command(self):
        self.assertEqual(self.invoke('--version').returncode, 0)
        self.assertEqual(self.invoke().returncode, 2)


if __name__ == '__main__':
    unittest.main()
