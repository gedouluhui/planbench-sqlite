from contextlib import closing
from copy import deepcopy
import json
from multiprocessing.process import BaseProcess
import os
from pathlib import Path
import sqlite3
import struct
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


class _RawPipe:
    def __init__(self, descriptor, payload=b''):
        self.descriptor = descriptor
        self.payload = payload
        self.recv_bytes_calls = 0
        self.closed = False

    def poll(self, timeout=0.0):
        return True

    def fileno(self):
        return self.descriptor

    def recv_bytes(self):
        self.recv_bytes_calls += 1
        return self.payload

    def close(self):
        self.closed = True
        os.close(self.descriptor)


class _RawContext:
    def __init__(self, payload):
        descriptor, sender = os.pipe()
        os.write(sender, payload)
        os.close(sender)
        self.pipe = _RawPipe(descriptor, payload)
        self.process = _EarlyExitProcess(None, None)

    def Pipe(self, duplex=True):
        return self.pipe, _ClosedPipe()

    def Process(self, target, args):
        return self.process


class _PartialStartProcess(_EarlyExitProcess):
    def __init__(self, target, args):
        super().__init__(target, args)
        self.alive = True

    def start(self):
        raise OSError('private partial startup location')

    def is_alive(self):
        return self.alive

    def terminate(self):
        self.terminated = True
        self.alive = False


class _UnkillableProcess(_EarlyExitProcess):
    def __init__(self, target, args):
        super().__init__(target, args)
        self.alive = True
        self.join_budgets = []

    def is_alive(self):
        return self.alive

    def join(self, timeout=None):
        self.join_budgets.append(timeout)

    def close(self):
        raise AssertionError('a live worker must not be closed')


class _UnkillableContext(_EarlyExitContext):
    def __init__(self, process):
        self.process = process
        self.clock = [0.0]

    def Process(self, target, args):
        return self.process

    def Pipe(self, duplex=True):
        return self, _ClosedPipe()

    def poll(self, timeout=0.0):
        self.clock[0] = 1.0
        return False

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

    def run_hard(self, case=None, timeout=15.0):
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

    def test_strict_schema_1_report_validation_rejects_contradictions(self):
        valid = self.run_hard()
        self.assertTrue(watchdog._valid_report(valid))

        def reject(change):
            value = deepcopy(valid)
            change(value)
            self.assertFalse(watchdog._valid_report(value))

        mutations = [
            lambda r: r.update(extra=True),
            lambda r: r.pop('environment'),
            lambda r: r.update(schema_version=True),
            lambda r: r.update(status='unknown'),
            lambda r: r['source'].update(extra=True),
            lambda r: r['source'].update(snapshot_bytes=True),
            lambda r: r['environment'].update(comparison_contract='other'),
            lambda r: r['equality'].update(extra=True),
            lambda r: r['equality'].clear(),
            lambda r: r['equality'].update(equivalent=False),
            lambda r: r['equality'].update(comparable=False),
            lambda r: r['equality'].update(schema_equal=False),
            lambda r: r['equality'].update(progress_ratio=float('nan')),
            lambda r: r.update(status='inconclusive'),
            lambda r: r.update(status='different'),
            lambda r: r['baseline'].update(extra=True),
            lambda r: r['baseline'].update(status='complete', error='contradiction'),
            lambda r: r['baseline'].update(row_count=True),
            lambda r: r['baseline'].update(row_count=4),
            lambda r: r['baseline'].update(result_bytes=0),
            lambda r: r['baseline'].update(result_sha256='0' * 63),
            lambda r: r['baseline'].update(progress_calls=-1),
            lambda r: r['baseline'].update(progress_calls=r['limits']['max_progress_calls'] + 1),
            lambda r: r['baseline'].update(row_count=r['limits']['max_rows'] + 1),
            lambda r: r['baseline'].update(result_bytes=r['limits']['max_result_bytes'] + 1),
            lambda r: r['source'].update(snapshot_bytes=r['limits']['max_database_bytes'] + 1),
            lambda r: r['baseline'].update(elapsed_seconds=float('inf')),
            lambda r: r['baseline']['plan'][0].update(extra=True),
            lambda r: r['baseline'].update(status='limit', error='late limit'),
            lambda r: r.update(notes=['ok', 3]),
            lambda r: r['difference'].update(matched_rows=4),
            lambda r: r['difference'].update(extra_rows=1),
            lambda r: r['difference'].update(first_mismatch={'row_index': 0}),
        ]
        for index, mutation in enumerate(mutations):
            with self.subTest(mutation=index):
                reject(mutation)

        different_case = deepcopy(self.case)
        different_case['candidate']['sql'] = 'SELECT 9 AS x'
        different = self.run_hard(different_case, timeout=15.0)
        self.assertEqual(different['status'], 'different')
        self.assertTrue(watchdog._valid_report(different))
        different['difference']['baseline_rows'] = 4
        self.assertFalse(watchdog._valid_report(different))
        different['difference'].update(matched_rows=3, missing_rows=0, extra_rows=0,
                                       missing_examples=[], extra_examples=[], examples_truncated=False)
        self.assertFalse(watchdog._valid_report(different), 'equal bags cannot be different in multiset mode')

        ordered_case = deepcopy(different_case)
        ordered_case['comparison'] = 'ordered'
        ordered = self.run_hard(ordered_case)
        self.assertEqual(ordered['status'], 'different')
        self.assertTrue(watchdog._valid_report(ordered))

    def test_schema_equal_evidence_must_match_arm_columns(self):
        case = deepcopy(self.case)
        case['candidate']['sql'] = 'SELECT 9 AS x'
        report = self.run_hard(case, timeout=15.0)
        self.assertEqual(report['status'], 'different')
        self.assertTrue(watchdog._valid_report(report))
        report['candidate']['columns'][0] = 'y'
        self.assertFalse(watchdog._valid_report(report))

    def test_malformed_equivalent_ipc_always_returns_sanitized_limit_evidence(self):
        valid = self.run_hard()
        malformed = []
        boolean_version = deepcopy(valid)
        boolean_version['schema_version'] = True
        malformed.append(boolean_version)
        malformed.append(dict(valid, equality={}))
        contradiction = deepcopy(valid)
        contradiction['equality']['equivalent'] = False
        malformed.append(contradiction)
        incomplete = deepcopy(valid)
        incomplete['baseline'].update(status='blocked', error=None)
        malformed.append(incomplete)
        for value in malformed:
            with self.subTest(payload=value['schema_version']):
                payload = json.dumps(value, separators=(',', ':')).encode('utf-8')
                context = _RawContext(struct.pack('>I', len(payload)) + payload)
                with patch.object(watchdog.multiprocessing, 'get_context', return_value=context):
                    report = self.run_hard(timeout=1.0)
                self.assertEqual(report['status'], 'inconclusive')
                self.assertEqual(report['baseline']['status'], 'limit')
                self.assertEqual(report['candidate']['status'], 'limit')
                self.assertIsNone(report['baseline']['result_sha256'])
                self.assertIsNone(report['candidate']['result_sha256'])
                self.assertIsNone(report['difference'])
                self.assertFalse(report['equality']['comparable'])
                self.assertIsNone(report['equality']['equivalent'])
                self.assertTrue(context.pipe.closed)
        compact = json.dumps(valid, separators=(',', ':'))
        duplicate = compact.replace('{"schema_version":1,',
                                    '{"schema_version":1,"schema_version":1,', 1).encode('utf-8')
        nonfinite = deepcopy(valid)
        nonfinite['baseline']['elapsed_seconds'] = float('nan')
        for payload in (duplicate, json.dumps(nonfinite).encode('utf-8')):
            with self.subTest(raw_malformed=True):
                context = _RawContext(struct.pack('>I', len(payload)) + payload)
                with patch.object(watchdog.multiprocessing, 'get_context', return_value=context):
                    report = self.run_hard(timeout=1.0)
                self.assertEqual(report['status'], 'inconclusive')
                self.assertEqual(report['baseline']['status'], 'limit')
                self.assertIsNone(report['difference'])

    def test_delayed_trailing_frame_byte_is_rejected_after_worker_exit(self):
        valid = self.run_hard()
        payload = json.dumps(valid, separators=(',', ':')).encode('utf-8')
        receiver, late_sender = os.pipe()
        os.write(late_sender, struct.pack('>I', len(payload)) + payload)

        class LateTrailingProcess(_EarlyExitProcess):
            def join(self, timeout=None):
                if timeout:
                    os.write(late_sender, b'x')

        class LateTrailingContext:
            def Pipe(self, duplex=True):
                return _RawPipe(receiver), _ClosedPipe()

            def Process(self, target, args):
                return LateTrailingProcess(target, args)

        context = LateTrailingContext()
        self.addCleanup(os.close, late_sender)
        with patch.object(watchdog.multiprocessing, 'get_context', return_value=context):
            report = self.run_hard(timeout=1.0)
        self.assertEqual(report['status'], 'inconclusive')
        self.assertIsNone(report['difference'])
        self.assertIn('trailing', report['equality']['reason'])

    def test_endpoint_close_interrupt_still_terminates_worker(self):
        process = _StuckProcess(None, None)
        context = _StuckContext(process)
        with patch.object(watchdog.multiprocessing, 'get_context', return_value=context), \
                patch.object(watchdog.time, 'monotonic', side_effect=lambda: process.clock[0]), \
                patch.object(context, 'close', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.run_hard(timeout=0.2)
        self.assertTrue(process.terminated or process.killed)
        self.assertFalse(process.is_alive())

    def test_terminate_interrupt_still_kills_and_reaps_worker(self):
        class InterruptTerminateProcess(_StuckProcess):
            def terminate(self):
                self.terminated = True
                raise KeyboardInterrupt()

        process = InterruptTerminateProcess(None, None)
        context = _StuckContext(process)
        with patch.object(watchdog.multiprocessing, 'get_context', return_value=context), \
                patch.object(watchdog.time, 'monotonic', side_effect=lambda: process.clock[0]):
            report = self.run_hard(timeout=0.2)
        self.assertTrue(process.killed)
        self.assertFalse(process.is_alive())
        self.assertEqual(report['status'], 'inconclusive')
        self.assertIn('cleanup', report['equality']['reason'].lower())

    def test_ordered_schema_and_row_change_is_valid_different_evidence(self):
        from planbench_sqlite.engine import run_experiment

        case = deepcopy(self.case)
        case['comparison'] = 'ordered'
        case['candidate']['sql'] = 'SELECT 2 AS y'
        report = run_experiment(case, base_dir=self.root)
        self.assertEqual(report['status'], 'different')
        self.assertFalse(report['equality']['schema_equal'])
        self.assertIsNotNone(report['difference']['first_mismatch'])
        self.assertTrue(watchdog._valid_report(report))
        self.assertEqual(self.run_hard(case, timeout=15.0)['status'], 'different')
        schema_only = deepcopy(case)
        schema_only['baseline']['sql'] = 'SELECT 1 AS x'
        schema_only['candidate']['sql'] = 'SELECT 1 AS y'
        schema_report = run_experiment(schema_only, base_dir=self.root)
        self.assertEqual(schema_report['status'], 'different')
        self.assertIsNone(schema_report['difference']['first_mismatch'])
        self.assertTrue(watchdog._valid_report(schema_report))
        self.assertEqual(self.run_hard(schema_only, timeout=15.0)['status'], 'different')

    def test_schema_and_example_evidence_matches_arms_and_totals(self):
        case = deepcopy(self.case)
        case['baseline']['sql'] = 'SELECT 1 AS x UNION ALL SELECT 1 AS x'
        case['candidate']['sql'] = 'SELECT 9 AS y'
        report = self.run_hard(case, timeout=15.0)
        self.assertEqual(report['status'], 'different')
        self.assertTrue(watchdog._valid_report(report))
        fabricated = deepcopy(report)
        fabricated['difference']['schema_changes'][0].update(baseline_name='fake', candidate_name='other')
        fabricated['difference']['schema_change_count'] = 99
        fabricated['difference']['examples_truncated'] = True
        self.assertFalse(watchdog._valid_report(fabricated))
        incomplete = deepcopy(report)
        incomplete['difference']['missing_examples'][0]['count'] = 1
        self.assertFalse(watchdog._valid_report(incomplete))

    def test_context_pipe_and_process_construction_failures_are_sanitized(self):
        for target in ('get_context', 'Pipe', 'Process'):
            with self.subTest(target=target):
                context = _EarlyExitContext()
                if target == 'get_context':
                    manager = patch.object(watchdog.multiprocessing, target,
                                           side_effect=RuntimeError('private construction detail'))
                else:
                    manager = patch.object(context, target,
                                           side_effect=RuntimeError('private construction detail'))
                with patch.object(watchdog.multiprocessing, 'get_context', return_value=context), manager:
                    try:
                        report = self.run_hard(timeout=1.0)
                    except Exception as exc:
                        self.fail('construction failure escaped: ' + type(exc).__name__)
                self.assertEqual(report['status'], 'inconclusive')
                self.assertEqual(report['baseline']['status'], 'limit')
                self.assertNotIn('private construction detail', json.dumps(report))

    def test_process_construction_failure_closes_both_pipe_endpoints(self):
        class TrackingPipe(_ClosedPipe):
            def __init__(self):
                self.closed = False

            def close(self):
                self.closed = True

        class FailingContext:
            def __init__(self):
                self.receiver, self.sender = TrackingPipe(), TrackingPipe()

            def Pipe(self, duplex=True):
                return self.receiver, self.sender

            def Process(self, target, args):
                raise RuntimeError('private process constructor')

        context = FailingContext()
        with patch.object(watchdog.multiprocessing, 'get_context', return_value=context):
            try:
                report = self.run_hard(timeout=1.0)
            except Exception as exc:
                self.fail('process construction failure escaped: ' + type(exc).__name__)
        self.assertEqual(report['status'], 'inconclusive')
        self.assertTrue(context.receiver.closed)
        self.assertTrue(context.sender.closed)

    def test_partial_start_failure_terminates_and_reaps_child(self):
        process = _PartialStartProcess(None, None)
        context = _EarlyExitContext()
        with patch.object(watchdog.multiprocessing, 'get_context', return_value=context), \
                patch.object(context, 'Process', return_value=process):
            report = self.run_hard(timeout=1.0)
        self.assertEqual(report['status'], 'inconclusive')
        self.assertTrue(process.terminated)
        self.assertFalse(process.is_alive())
        self.assertNotIn('private partial startup location', json.dumps(report))

    def test_unkillable_worker_fails_closed_after_final_reap_attempt(self):
        process = _UnkillableProcess(None, None)
        with self.assertRaisesRegex(RuntimeError, 'cleanup'):
            watchdog._stop(process, time.monotonic())
        self.assertTrue(process.terminated)
        self.assertTrue(process.killed)
        self.assertIsNone(process.join_budgets[-1], 'pathological cleanup needs a final blocking reap')

        process = _UnkillableProcess(None, None)
        context = _UnkillableContext(process)
        with patch.object(watchdog.multiprocessing, 'get_context', return_value=context), \
                patch.object(watchdog.time, 'monotonic', side_effect=lambda: context.clock[0]):
            report = self.run_hard(timeout=0.2)
        self.assertEqual(report['status'], 'inconclusive')
        self.assertIn('cleanup', report['equality']['reason'].lower())
        self.assertIsNone(report['difference'])

    def raw_pipe(self, data):
        receiver, sender = os.pipe()
        os.write(sender, data)
        self.addCleanup(os.close, receiver)
        self.addCleanup(os.close, sender)
        return _RawPipe(receiver)

    def test_partial_frame_header_and_body_wait_only_until_deadline(self):
        receive = getattr(watchdog, '_recv_bytes', None)
        self.assertIsNotNone(receive, 'bounded frame reader must exist')
        for data in (b'\x00\x00', struct.pack('>I', 10) + b'ab'):
            with self.subTest(size=len(data)):
                started = time.monotonic()
                result = receive(self.raw_pipe(data), started + 0.08)
                elapsed = time.monotonic() - started
                self.assertIsNone(result)
                self.assertGreaterEqual(elapsed, 0.04)
                self.assertLess(elapsed, 1.0)

    def test_oversized_frame_is_rejected_before_body_read_or_allocation(self):
        receive = getattr(watchdog, '_recv_bytes', None)
        self.assertIsNotNone(receive, 'bounded frame reader must exist')
        started = time.monotonic()
        with self.assertRaisesRegex(ValueError, 'oversized'):
            receive(self.raw_pipe(struct.pack('>I', watchdog._MAX_REPORT_BYTES + 1)), started + 1.0)
        self.assertLess(time.monotonic() - started, 0.5)

    def test_trailing_frame_bytes_are_rejected(self):
        receive = getattr(watchdog, '_recv_bytes', None)
        self.assertIsNotNone(receive, 'bounded frame reader must exist')
        body = b'{}'
        frame = struct.pack('>I', len(body)) + body
        with self.assertRaisesRegex(ValueError, 'trailing'):
            receive(self.raw_pipe(frame + b'x'), time.monotonic() + 1.0)

    def test_invalid_config_raises_before_spawning(self):
        self.case['schema_version'] = True
        with patch.object(watchdog.multiprocessing, 'get_context', side_effect=AssertionError('must not spawn')):
            with self.assertRaises(ValueError):
                self.run_hard(timeout=1.0)
        with self.assertRaises(ValueError):
            self.run_hard(timeout=float('nan'))


if __name__ == '__main__':
    unittest.main()
