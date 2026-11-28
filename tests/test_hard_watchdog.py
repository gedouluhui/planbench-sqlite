from contextlib import closing
import json
from multiprocessing.process import BaseProcess
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

try:
    from planbench_sqlite import watchdog
except ImportError:
    watchdog = None


class _ClosedPipe:
    def poll(self, timeout=0.0):
        return True

    def recv(self):
        raise EOFError('worker exited without a report')

    def recv_bytes(self):
        raise EOFError('worker exited without a report')

    def close(self):
        pass


class _EarlyExitProcess:
    pid = 12345

    def __init__(self, target, args):
        self.target = target
        self.args = args
        self.terminated = False
        self.killed = False

    def start(self):
        pass

    def is_alive(self):
        return False

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True

    def join(self, timeout=None):
        return None


class _EarlyExitContext:
    def Pipe(self, duplex=True):
        return _ClosedPipe(), _ClosedPipe()

    def Process(self, target, args):
        return _EarlyExitProcess(target, args)


class _StuckProcess(_EarlyExitProcess):
    def __init__(self, target, args, *, report=False, resist_terminate=False):
        super().__init__(target, args)
        self.alive = True
        self.report = report
        self.resist_terminate = resist_terminate
        self.join_budgets = []
        self.clock = [0.0]

    def is_alive(self):
        return self.alive

    def terminate(self):
        self.terminated = True
        if not self.resist_terminate:
            self.alive = False

    def kill(self):
        self.killed = True
        self.alive = False

    def join(self, timeout=None):
        self.join_budgets.append(timeout)
        if timeout:
            self.clock[0] += timeout
        return None


class _StuckContext:
    def __init__(self, process):
        self.process = process

    def Pipe(self, duplex=True):
        receiver = self
        return receiver, _ClosedPipe()

    def Process(self, target, args):
        return self.process

    def poll(self, timeout=0.0):
        self.process.clock[0] += 0.05
        return self.process.report

    def recv_bytes(self):
        return json.dumps({'schema_version': 1, 'status': 'equivalent',
                           'source': {'snapshot_bytes': None}, 'equality': {},
                           'baseline': {'status': 'complete'},
                           'candidate': {'status': 'complete'}}).encode('utf-8')

    def close(self):
        pass


class HardWatchdogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = self.root / 'watchdog.sqlite'
        with closing(sqlite3.connect(self.db)) as con, con:
            con.executescript('CREATE TABLE t(x); INSERT INTO t VALUES(1),(2),(3);')
        self.case = {
            'schema_version': 1,
            'database': self.db.name,
            'baseline': {'sql': 'SELECT x FROM t ORDER BY x'},
            'candidate': {'sql': 'SELECT x FROM t ORDER BY x',
                          'indexes': [{'name': 'by_x', 'table': 't', 'columns': ['x']}]},
        }

    def run_hard(self, case=None, timeout=5.0):
        self.assertIsNotNone(watchdog, 'hard watchdog API must be implemented')
        return watchdog.run_experiment_hard(case or self.case, base_dir=self.root, timeout_seconds=timeout)

    def test_recursive_sqlite_query_is_stopped_by_outer_deadline(self):
        self.case['baseline'] = {
            'sql': ('WITH RECURSIVE cnt(x) AS (VALUES(1) UNION ALL '
                    'SELECT x+1 FROM cnt WHERE x < 1000000000000) SELECT sum(x) FROM cnt')
        }
        self.case['candidate'] = {'sql': self.case['baseline']['sql']}
        self.case['limits'] = {'timeout_seconds': 30, 'max_progress_calls': 50_000_000}
        started = time.monotonic()
        report = self.run_hard(timeout=0.75)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 5.0, 'worker startup, cancellation and reaping must be prompt')
        self.assertEqual(report['schema_version'], 1)
        self.assertEqual(report['status'], 'inconclusive')
        self.assertEqual(report['baseline']['status'], 'limit')
        self.assertEqual(report['candidate']['status'], 'limit')
        self.assertIsNone(report['baseline']['result_sha256'])
        self.assertIsNone(report['candidate']['result_sha256'])
        self.assertIsNone(report['source']['snapshot_bytes'])
        self.assertIsNone(report['difference'])
        self.assertFalse(report['equality']['comparable'])
        self.assertIsNone(report['equality']['equivalent'])
        text = json.dumps(report)
        self.assertNotIn('Traceback', text)
        self.assertNotIn('sqlite3.', text)
        self.assertNotIn(str(self.root), text)

    def test_early_worker_exit_is_fail_closed(self):
        with patch.object(watchdog.multiprocessing, 'get_context', return_value=_EarlyExitContext()):
            started = time.monotonic()
            report = self.run_hard(timeout=1.0)
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertEqual(report['status'], 'inconclusive')
        self.assertEqual(report['baseline']['status'], 'limit')
        self.assertEqual(report['candidate']['status'], 'limit')
        self.assertIsNone(report['equality']['equivalent'])
        self.assertIn('worker', report['equality']['reason'].lower())

    def test_worker_start_failure_is_fail_closed_and_sanitized(self):
        process = _EarlyExitProcess(None, None)
        with patch.object(watchdog.multiprocessing, 'get_context', return_value=_EarlyExitContext()), \
                patch.object(process, 'start', side_effect=OSError('private startup location')):
            context = watchdog.multiprocessing.get_context()
            with patch.object(context, 'Process', return_value=process):
                report = self.run_hard(timeout=1.0)
        self.assertEqual(report['status'], 'inconclusive')
        self.assertEqual(report['baseline']['status'], 'limit')
        self.assertNotIn('private startup location', json.dumps(report))
        self.assertNotIn('Traceback', json.dumps(report))

    def test_successful_hard_path_preserves_equivalence(self):
        report = self.run_hard(timeout=5.0)
        self.assertEqual(report['status'], 'equivalent')
        self.assertIs(report['equality']['equivalent'], True)
        self.assertEqual(report['baseline']['status'], 'complete')
        self.assertEqual(report['candidate']['status'], 'complete')
        self.assertEqual(report['source']['snapshot_bytes'], self.db.stat().st_size)
        self.assertEqual(report['baseline']['row_count'], 3)

    def test_live_worker_report_is_rejected_at_deadline(self):
        process = _StuckProcess(None, None, report=True)
        context = _StuckContext(process)
        with patch.object(watchdog.multiprocessing, 'get_context', return_value=context), \
                patch.object(watchdog.time, 'monotonic', side_effect=lambda: process.clock[0]):
            report = self.run_hard(timeout=0.2)
        self.assertTrue(process.terminated)
        self.assertFalse(process.is_alive())
        self.assertEqual(report['status'], 'inconclusive')
        self.assertEqual(report['baseline']['status'], 'limit')
        self.assertTrue(all(budget <= 0.200000001 for budget in process.join_budgets))

    def test_terminate_escalates_to_kill_with_bounded_joins(self):
        process = _StuckProcess(None, None, resist_terminate=True)
        context = _StuckContext(process)
        with patch.object(watchdog.multiprocessing, 'get_context', return_value=context), \
                patch.object(watchdog.time, 'monotonic', side_effect=lambda: process.clock[0]):
            report = self.run_hard(timeout=0.2)
        self.assertTrue(process.terminated)
        self.assertTrue(process.killed)
        self.assertFalse(process.is_alive())
        self.assertEqual(report['status'], 'inconclusive')
        self.assertTrue(all(budget <= 0.200000001 for budget in process.join_budgets))
        self.assertGreater(process.join_budgets[-1], 0.01, 'kill escalation needs a meaningful reap budget')

    def test_real_timed_out_worker_has_exited_before_return(self):
        self.case['baseline'] = {
            'sql': ('WITH RECURSIVE cnt(x) AS (VALUES(1) UNION ALL '
                    'SELECT x+1 FROM cnt WHERE x < 1000000000000) SELECT sum(x) FROM cnt')
        }
        self.case['candidate'] = {'sql': self.case['baseline']['sql']}
        self.case['limits'] = {'timeout_seconds': 30, 'max_progress_calls': 50_000_000}
        real_stop = watchdog._stop
        real_close = BaseProcess.close
        workers = []
        exitcodes = []
        closed = []

        def track_stop(process, deadline):
            workers.append(process)
            return real_stop(process, deadline)

        def track_close(process):
            exitcodes.append(process.exitcode)
            closed.append(True)
            return real_close(process)

        def cleanup_worker():
            if workers and not closed and workers[0].is_alive():
                workers[0].kill()
                workers[0].join(1.0)

        self.addCleanup(cleanup_worker)
        with patch.object(watchdog, '_stop', side_effect=track_stop), \
                patch.object(BaseProcess, 'close', track_close):
            report = self.run_hard(timeout=0.75)
        self.assertEqual(report['status'], 'inconclusive')
        self.assertEqual(len(workers), 1)
        self.assertEqual(len(exitcodes), 1)
        self.assertIsNotNone(exitcodes[0], 'timed-out native worker must be reaped before return')

    def test_deadline_too_short_for_worker_startup_fails_without_spawning(self):
        with patch.object(watchdog.multiprocessing, 'get_context',
                          side_effect=AssertionError('must not spawn')):
            report = self.run_hard(timeout=0.01)
        self.assertEqual(report['status'], 'inconclusive')
        self.assertEqual(report['baseline']['status'], 'limit')
        self.assertEqual(report['candidate']['status'], 'limit')
        self.assertIn('startup', report['equality']['reason'].lower())

    def test_invalid_config_raises_before_spawning(self):
        self.case['schema_version'] = True
        with patch.object(watchdog.multiprocessing, 'get_context', side_effect=AssertionError('must not spawn')):
            with self.assertRaises(ValueError):
                self.run_hard(timeout=1.0)
        with self.assertRaises(ValueError):
            self.run_hard(timeout=float('nan'))


if __name__ == '__main__':
    unittest.main()
