"""Hard process deadline around the trusted in-process SQLite experiment.

The worker is not a security sandbox. The parent bounds startup observation,
IPC and shutdown; it never performs a blocking receive or join past the outer
deadline. Process scheduling and kernel I/O are still controlled by the OS.
"""
from __future__ import annotations

import json
import math
import multiprocessing
import os
import re
import struct
import time
from itertools import zip_longest
from pathlib import Path

from .engine import _run_validated, new_report
from .engine_config import MAX_LIMITS, validate_config
from .lab import _new_report as _new_lab_report
from .lab import _run_lab_validated, validate_lab_config

_MAX_REPORT_BYTES = 4 * 1024 * 1024
# Synchronous process creation cannot itself be interrupted. Very small budgets
# therefore fail closed instead of risking a worker that outlives its deadline.
_MIN_WORKER_TIMEOUT_SECONDS = 0.1
_ARM_KEYS = {'status', 'sql', 'index_definitions', 'plan', 'columns', 'row_count',
             'result_bytes', 'result_sha256', 'progress_calls', 'elapsed_seconds', 'error'}
_DIFFERENCE_KEYS = {'mode', 'baseline_rows', 'candidate_rows', 'matched_rows',
                    'missing_rows', 'extra_rows', 'schema_changes', 'schema_change_count',
                    'missing_examples', 'extra_examples', 'first_mismatch', 'examples_limit',
                    'examples_truncated'}
_CELL_TYPES = {'NULL', 'INTEGER', 'REAL', 'TEXT', 'BLOB', 'ABSENT'}


class _WorkerCleanupError(RuntimeError):
    """A worker could not be positively reaped; no raw OS detail is exposed."""


def _worker_main(connection, config, base_dir, mode='experiment'):
    """Top-level spawn target: return bounded schema JSON or no report at all."""
    try:
        report = _run_lab_validated(config, base_dir) if mode == 'lab' else _run_validated(config, base_dir)
        payload = json.dumps(report, ensure_ascii=False, allow_nan=False,
                             separators=(',', ':')).encode('utf-8')
        if len(payload) <= _MAX_REPORT_BYTES:
            frame = struct.pack('>I', len(payload)) + payload
            if os.name == 'nt':
                # Windows PipeConnection transports one unframed message.
                connection.send_bytes(frame)
            else:
                # POSIX Connection adds its own framing in send_bytes(); write
                # the application frame directly so both platforms parse the
                # same four-byte length header.
                view = memoryview(frame)
                while view:
                    written = os.write(connection.fileno(), view)
                    view = view[written:]
    except BaseException:
        # Exception literals and tracebacks can contain input or private paths.
        # An early/empty exit is classified as inconclusive by the parent.
        pass
    finally:
        connection.close()


def _failed_report(config, base_dir, reason):
    path = (Path(base_dir) / config['database']).resolve()
    report = new_report(config, path)
    for label in ('baseline', 'candidate'):
        report[label].update(status='limit', error=reason)
    report['equality']['reason'] = reason
    report['notes'].append(
        'The outer worker deadline covers startup observation, IPC and shutdown; incomplete evidence is discarded.')
    return report


def _failed_lab_report(config, base_dir, reason):
    path = (Path(base_dir) / config['database']).resolve()
    report = _new_lab_report(config, path)
    arm_input = {'sql': config['sql'], 'parameters': list(config['parameters']), 'indexes': []}
    baseline = new_report({
        'schema_version': 1, 'title': config['title'], 'database': config['database'],
        'baseline': arm_input, 'candidate': arm_input, 'comparison': config['comparison'],
        'limits': config['limits'],
    }, path)['baseline']
    baseline.update(status='limit', error=reason)
    report['arms'].append({'id': 'baseline', 'label': 'Baseline', 'execution': 'limit',
                           'status': 'baseline', 'recipe': None, 'reason': reason,
                           'arm': baseline, 'difference': None})
    for number, entry in enumerate(config['indexes'], 1):
        arm = dict(baseline)
        arm['index_definitions'] = []
        label = entry['definition']['name'] if entry['definition'] else 'Invalid recipe ' + str(number)
        report['arms'].append({'id': 'index-' + str(number).zfill(2), 'label': label,
                               'execution': 'limit', 'status': 'inconclusive',
                               'recipe': entry['recipe'], 'reason': reason,
                               'arm': arm, 'difference': None})
    report['counts'].update(equivalent=0, different=0, inconclusive=len(config['indexes']))
    report['status'] = 'inconclusive'
    report['notes'].append(
        'The outer worker deadline covers startup observation, IPC and shutdown; incomplete evidence is discarded.')
    return report


def _valid_lab_report(value):
    if not _exact_object(value, {'schema_version', 'kind', 'title', 'status', 'comparison',
                                 'parameter_count', 'environment', 'source', 'limits', 'counts',
                                 'arms', 'notes'}):
        return False
    if type(value['schema_version']) is not int or value['schema_version'] != 1 or value['kind'] != 'lab':
        return False
    if not _text(value['title']) or value['status'] not in ('equivalent', 'different', 'inconclusive'):
        return False
    if value['comparison'] not in ('multiset', 'ordered') or not _integer(value['parameter_count']):
        return False
    environment = value['environment']
    if not _exact_object(environment, {'python', 'sqlite', 'tool_version', 'comparison_contract'}):
        return False
    if not all(_text(environment[key]) for key in environment) or environment['comparison_contract'] != 'typed-rows/v1':
        return False
    source = value['source']
    if not _exact_object(source, {'database', 'snapshot_bytes'}) or not _text(source['database']):
        return False
    if source['snapshot_bytes'] is not None and not _integer(source['snapshot_bytes']):
        return False
    if not _valid_limits(value['limits']) or type(value['notes']) is not list or not all(_text(note) for note in value['notes']):
        return False
    arms = value['arms']
    if type(arms) is not list or not 1 <= len(arms) <= 33:
        return False
    for index, item in enumerate(arms):
        if not _exact_object(item, {'id', 'label', 'execution', 'status', 'recipe', 'reason', 'arm', 'difference'}):
            return False
        expected_id = 'baseline' if index == 0 else 'index-' + str(index).zfill(2)
        if item['id'] != expected_id or not _text(item['label']) or not _text(item['reason']):
            return False
        if item['execution'] not in ('complete', 'blocked', 'limit', 'error') or not _valid_arm(item['arm']):
            return False
        if item['execution'] != ('complete' if item['arm']['status'] == 'complete' else item['arm']['status']):
            return False
        if item['arm']['row_count'] > value['limits']['max_rows'] or item['arm']['result_bytes'] > value['limits']['max_result_bytes'] or item['arm']['progress_calls'] > value['limits']['max_progress_calls']:
            return False
        if index == 0:
            if item['status'] != 'baseline' or item['recipe'] is not None or item['difference'] is not None:
                return False
            continue
        if item['execution'] == 'complete':
            try:
                validate_config({
                    'schema_version': 1, 'title': 'Index recipe', 'database': 'unused.sqlite',
                    'baseline': {'sql': 'SELECT 1'},
                    'candidate': {'sql': 'SELECT 1', 'indexes': [item['recipe']]},
                })
            except (ValueError, TypeError, OverflowError, RecursionError):
                return False
        if item['status'] not in ('equivalent', 'different', 'inconclusive'):
            return False
        if arms[0]['arm']['status'] != 'complete' or item['arm']['status'] != 'complete':
            if item['status'] != 'inconclusive' or item['difference'] is not None:
                return False
            continue
        schema_equal = arms[0]['arm']['columns'] == item['arm']['columns']
        equivalent = item['status'] == 'equivalent'
        if equivalent and not schema_equal:
            return False
        pseudo = {'baseline': arms[0]['arm'], 'candidate': item['arm'],
                  'comparison': value['comparison'], 'status': item['status'],
                  'equality': {'schema_equal': schema_equal, 'equivalent': equivalent}}
        if not _valid_difference(item['difference'], pseudo):
            return False
    candidates = arms[1:]
    counts = {'total': len(candidates), **{state: sum(item['status'] == state for item in candidates)
                                          for state in ('equivalent', 'different', 'inconclusive')}}
    if value['counts'] != counts:
        return False
    expected = ('inconclusive' if arms[0]['execution'] != 'complete' or any(item['status'] == 'inconclusive' for item in candidates)
                else 'different' if any(item['status'] == 'different' for item in candidates)
                else 'equivalent')
    if value['status'] != expected:
        return False
    if source['snapshot_bytes'] is not None and source['snapshot_bytes'] > value['limits']['max_database_bytes']:
        return False
    if (value['status'] != 'inconclusive' or any(item['execution'] == 'complete' for item in arms)) and source['snapshot_bytes'] is None:
        return False
    return True


def _decode_lab_report(payload):
    value = json.loads(payload.decode('utf-8'), object_pairs_hook=_json_object,
                       parse_constant=_reject_json_constant)
    if not _valid_lab_report(value):
        raise ValueError('malformed worker lab report')
    return value


def _exact_object(value, keys):
    return type(value) is dict and set(value) == set(keys)


def _text(value, *, nonempty=True):
    if type(value) is not str or (nonempty and not value) or '\x00' in value:
        return False
    try:
        value.encode('utf-8')
    except UnicodeError:
        return False
    return True


def _integer(value, minimum=0):
    return type(value) is int and value >= minimum


def _number(value, minimum=0.0):
    return type(value) in (int, float) and math.isfinite(value) and value >= minimum


def _fingerprint(value):
    return type(value) is str and re.fullmatch(r'[0-9a-f]{64}', value) is not None


def _valid_plan(value):
    if type(value) is not list or len(value) > 10000:
        return False
    for node in value:
        if not _exact_object(node, {'id', 'parent', 'auxiliary', 'detail'}):
            return False
        if not _integer(node['id']) or not (node['parent'] is None or _integer(node['parent'])):
            return False
        if type(node['auxiliary']) is not int or node['auxiliary'] < 0 or not _text(node['detail'], nonempty=False):
            return False
    return True


def _valid_arm(value):
    if not _exact_object(value, _ARM_KEYS):
        return False
    if value['status'] not in ('complete', 'blocked', 'limit', 'error'):
        return False
    if not _text(value['sql']):
        return False
    if type(value['index_definitions']) is not list or not all(_text(item) for item in value['index_definitions']):
        return False
    if not _valid_plan(value['plan']):
        return False
    if type(value['columns']) is not list or not all(_text(item, nonempty=False) for item in value['columns']):
        return False
    if not all(_integer(value[key]) for key in ('row_count', 'result_bytes', 'progress_calls')):
        return False
    if not _number(value['elapsed_seconds']):
        return False
    if value['row_count'] == 0 and value['result_bytes'] != 0:
        return False
    if value['row_count'] > 0 and value['result_bytes'] == 0:
        return False
    if value['status'] == 'complete':
        if value['error'] is not None or not _fingerprint(value['result_sha256']):
            return False
    elif not _text(value['error']) or value['result_sha256'] is not None:
        return False
    return True


def _valid_limits(value):
    if not _exact_object(value, MAX_LIMITS):
        return False
    for key, ceiling in MAX_LIMITS.items():
        item = value[key]
        if key == 'timeout_seconds':
            if type(item) not in (int, float) or not math.isfinite(item) or not 0.001 <= item <= ceiling:
                return False
        elif not _integer(item, 1) or item > ceiling:
            return False
    return True


def _valid_schema_change(value):
    return (_exact_object(value, {'column_index', 'baseline_name', 'candidate_name'})
            and _integer(value['column_index'])
            and (value['baseline_name'] is None or _text(value['baseline_name'], nonempty=False))
            and (value['candidate_name'] is None or _text(value['candidate_name'], nonempty=False))
            and value['baseline_name'] != value['candidate_name'])


def _valid_example(value, arm, total):
    if not _exact_object(value, {'row_index', 'count', 'column_types', 'column_count', 'columns_truncated'}):
        return False
    types = value['column_types']
    return (_integer(value['row_index']) and value['row_index'] < arm['row_count']
            and _integer(value['count'], 1) and value['count'] <= total
            and type(types) is list and 0 < len(types) <= 10
            and all(type(item) is str and item in _CELL_TYPES - {'ABSENT'} for item in types)
            and _integer(value['column_count'], 1)
            and value['column_count'] == len(arm['columns'])
            and type(value['columns_truncated']) is bool
            and value['columns_truncated'] == (value['column_count'] > len(types)))


def _valid_first_mismatch(value, baseline, candidate):
    if not _exact_object(value, {'row_index', 'columns', 'column_change_count'}):
        return False
    columns = value['columns']
    if not _integer(value['row_index']) or value['row_index'] >= max(baseline['row_count'], candidate['row_count']):
        return False
    if type(columns) is not list or len(columns) > 10:
        return False
    width = max(len(baseline['columns']), len(candidate['columns']))
    for column in columns:
        if not _exact_object(column, {'column_index', 'baseline_type', 'candidate_type'}):
            return False
        if not _integer(column['column_index']) or column['column_index'] >= width:
            return False
        if column['baseline_type'] not in _CELL_TYPES or column['candidate_type'] not in _CELL_TYPES:
            return False
    return _integer(value['column_change_count'], 1) and value['column_change_count'] >= len(columns)


def _valid_difference(value, report):
    if not _exact_object(value, _DIFFERENCE_KEYS):
        return False
    baseline, candidate, equality = report['baseline'], report['candidate'], report['equality']
    if value['mode'] != report['comparison']:
        return False
    if not all(_integer(value[key]) for key in ('baseline_rows', 'candidate_rows', 'matched_rows',
                                                'missing_rows', 'extra_rows', 'schema_change_count')):
        return False
    if (value['baseline_rows'] != baseline['row_count']
            or value['candidate_rows'] != candidate['row_count']
            or value['matched_rows'] + value['missing_rows'] != value['baseline_rows']
            or value['matched_rows'] + value['extra_rows'] != value['candidate_rows']):
        return False
    changes = value['schema_changes']
    if type(changes) is not list or len(changes) > 10 or not all(_valid_schema_change(item) for item in changes):
        return False
    expected_changes = [(index, x, y) for index, (x, y) in
                        enumerate(zip_longest(baseline['columns'], candidate['columns'])) if x != y]
    if value['schema_change_count'] != len(expected_changes) or len(changes) > len(expected_changes):
        return False
    for item, (index, baseline_name, candidate_name) in zip(changes, expected_changes, strict=False):
        if (item['column_index'] != index or item['baseline_name'] != baseline_name
                or item['candidate_name'] != candidate_name):
            return False
    if (value['schema_change_count'] == 0) != equality['schema_equal']:
        return False
    if value['examples_limit'] != 10 or type(value['examples_truncated']) is not bool:
        return False
    truncated = value['schema_change_count'] > len(changes)
    for key, arm, total in [('missing_examples', baseline, value['missing_rows']),
                            ('extra_examples', candidate, value['extra_rows'])]:
        examples = value[key]
        if type(examples) is not list or len(examples) > 10:
            return False
        if not all(_valid_example(item, arm, total) for item in examples):
            return False
        if sum(item['count'] for item in examples) > total:
            return False
        if sum(item['count'] for item in examples) < total:
            truncated = True
        if len({item['row_index'] for item in examples}) != len(examples):
            return False
        if (total > 0) != bool(examples):
            return False
        truncated |= any(item['columns_truncated'] for item in examples)
    mismatch = value['first_mismatch']
    if report['comparison'] == 'ordered' and report['status'] == 'different':
        if mismatch is None:
            if equality['schema_equal']:
                return False
        else:
            if not _valid_first_mismatch(mismatch, baseline, candidate):
                return False
            truncated |= mismatch['column_change_count'] > len(mismatch['columns'])
    elif mismatch is not None:
        return False
    if value['examples_truncated'] != truncated:
        return False
    if equality['equivalent'] is True:
        return (value['missing_rows'] == value['extra_rows'] == value['schema_change_count'] == 0
                and baseline['columns'] == candidate['columns']
                and baseline['row_count'] == candidate['row_count']
                and baseline['result_bytes'] == candidate['result_bytes']
                and baseline['result_sha256'] == candidate['result_sha256'])
    if (equality['equivalent'] is False and value['mode'] == 'multiset'
            and equality['schema_equal'] and value['missing_rows'] == value['extra_rows'] == 0):
        return False
    return True


def _valid_report(value):
    """Accept only the exact schema-1 evidence emitted by the trusted worker."""
    if not _exact_object(value, {'schema_version', 'title', 'status', 'comparison', 'environment',
                                 'difference', 'source', 'limits', 'baseline', 'candidate',
                                 'equality', 'notes'}):
        return False
    if type(value['schema_version']) is not int or value['schema_version'] != 1:
        return False
    if not _text(value['title']) or value['status'] not in ('equivalent', 'different', 'inconclusive'):
        return False
    if value['comparison'] not in ('multiset', 'ordered'):
        return False
    environment = value['environment']
    if not _exact_object(environment, {'python', 'sqlite', 'tool_version', 'comparison_contract'}):
        return False
    if not all(_text(environment[key]) for key in environment) or environment['comparison_contract'] != 'typed-rows/v1':
        return False
    source = value['source']
    if not _exact_object(source, {'database', 'snapshot_bytes'}) or not _text(source['database']):
        return False
    if source['snapshot_bytes'] is not None and not _integer(source['snapshot_bytes']):
        return False
    if not _valid_limits(value['limits']) or not _valid_arm(value['baseline']) or not _valid_arm(value['candidate']):
        return False
    limits = value['limits']
    if source['snapshot_bytes'] is not None and source['snapshot_bytes'] > limits['max_database_bytes']:
        return False
    for arm in (value['baseline'], value['candidate']):
        if (arm['row_count'] > limits['max_rows']
                or arm['result_bytes'] > limits['max_result_bytes']
                or arm['progress_calls'] > limits['max_progress_calls']):
            return False
    if type(value['notes']) is not list or not all(_text(note) for note in value['notes']):
        return False
    equality = value['equality']
    if not _exact_object(equality, {'comparable', 'equivalent', 'schema_equal', 'reason', 'progress_ratio'}):
        return False
    if type(equality['comparable']) is not bool or not _text(equality['reason']):
        return False
    if value['status'] == 'inconclusive':
        return (equality['comparable'] is False and equality['equivalent'] is None
                and equality['schema_equal'] is None and equality['progress_ratio'] is None
                and value['difference'] is None)
    baseline, candidate = value['baseline'], value['candidate']
    if baseline['status'] != 'complete' or candidate['status'] != 'complete':
        return False
    if equality['comparable'] is not True or type(equality['schema_equal']) is not bool:
        return False
    if equality['schema_equal'] != (baseline['columns'] == candidate['columns']):
        return False
    if type(equality['equivalent']) is not bool or equality['equivalent'] != (value['status'] == 'equivalent'):
        return False
    if equality['equivalent'] and not equality['schema_equal']:
        return False
    if source['snapshot_bytes'] is None or not _valid_difference(value['difference'], value):
        return False
    ratio = equality['progress_ratio']
    if equality['equivalent'] is False:
        return ratio is None
    if ratio is None:
        return True
    return (_number(ratio) and baseline['progress_calls'] > 0
            and ratio == candidate['progress_calls'] / baseline['progress_calls'])


def _json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate worker report key')
        result[key] = value
    return result


def _reject_json_constant(value):
    raise ValueError('nonfinite worker report number')


def _decode_report(payload):
    value = json.loads(payload.decode('utf-8'), object_pairs_hook=_json_object,
                       parse_constant=_reject_json_constant)
    if not _valid_report(value):
        raise ValueError('malformed worker report')
    return value


def _windows_pipe_descriptor(connection):
    """Return a native Windows pipe handle, or a CRT descriptor for test pipes."""
    if os.name != 'nt':
        return connection.fileno(), False, None
    from multiprocessing.connection import PipeConnection  # type: ignore[attr-defined, unused-ignore]

    if not isinstance(connection, PipeConnection):
        if os.name == 'nt':
            import msvcrt

            return None, False, msvcrt.get_osfhandle(connection.fileno())  # type: ignore[attr-defined, unused-ignore]
        return connection.fileno(), False, None
    # PipeConnection owns an overlapped HANDLE, not a CRT descriptor. Windows
    # os.read/os.set_blocking cannot safely drive this handle; use the matching
    # bounded overlapped primitives below. POSIX uses os.set_blocking/os.read.
    return None, False, connection.fileno()


def _windows_available(handle):
    """Return bytes already available, avoiding a blocking Windows pipe read."""
    from multiprocessing.connection import _winapi  # type: ignore[attr-defined]

    try:
        return _winapi.PeekNamedPipe(handle)[0]
    except OSError as exc:
        if getattr(exc, 'winerror', None) == _winapi.ERROR_BROKEN_PIPE:
            return 0
        raise


def _windows_read(handle, size, budget):
    """Read at most size bytes with a cancellable, deadline-bounded wait."""
    from multiprocessing.connection import _winapi  # type: ignore[attr-defined]

    overlapped, error = _winapi.ReadFile(handle, size, overlapped=True)
    if error == _winapi.ERROR_IO_PENDING:
        waited = _winapi.WaitForMultipleObjects([overlapped.event], False,
                                                max(0, min(50, int(budget * 1000))))
        if waited != _winapi.WAIT_OBJECT_0:
            overlapped.cancel()
            raise BlockingIOError
    count, error = overlapped.GetOverlappedResult(True)
    if error == _winapi.ERROR_BROKEN_PIPE:
        return b''
    if error not in (0, _winapi.ERROR_MORE_DATA):
        raise OSError(error, 'Could not read worker pipe')
    return bytes(overlapped.getbuffer())[:count]


def _recv_bytes(connection, deadline):
    """Read exactly one bounded frame without allocating before its size check.

    Returns None when the deadline expires. Truncated, oversized and trailing
    frames raise ValueError. The receive endpoint is owned by the caller.
    """
    descriptor, owned, windows_handle = _windows_pipe_descriptor(connection)
    try:
        if windows_handle is None:
            os.set_blocking(descriptor, False)  # type: ignore[attr-defined, unused-ignore]  # POSIX-only path

        def remaining():
            value = deadline - time.monotonic()
            return value if value > 0 else 0.0

        data = bytearray()

        def read_more(limit):
            budget = remaining()
            if budget <= 0:
                return False
            if not connection.poll(min(0.05, budget)):
                return True
            request = min(65536, limit)
            if windows_handle is not None:
                # PipeConnection uses message-mode overlapped I/O. A read at
                # least as wide as its internal header avoids partial-message
                # semantics while still bounding pre-size-check buffering.
                request = max(128, request)
                request = min(request, _windows_available(windows_handle))
                if request == 0:
                    time.sleep(min(0.005, budget))
                    return True
            try:
                chunk = (_windows_read(windows_handle, request, budget) if windows_handle is not None
                         else os.read(descriptor, request))
            except (BlockingIOError, InterruptedError):
                return True
            if not chunk:
                raise ValueError('truncated worker frame')
            data.extend(chunk)
            return True

        while len(data) < 4:
            if not read_more(4):
                return None
        size = struct.unpack('>I', data[:4])[0]
        if size > _MAX_REPORT_BYTES:
            raise ValueError('oversized worker report frame')
        total = 4 + size
        while len(data) < total:
            if not read_more(total - len(data)):
                return None
        if len(data) > total:
            raise ValueError('trailing worker frame data')
        if remaining() <= 0:
            return None
        try:
            has_trailing = connection.poll(0)
        except BrokenPipeError:
            has_trailing = False
        except OSError as exc:
            if getattr(exc, 'winerror', None) != 109:
                raise
            has_trailing = False
        if has_trailing:
            if windows_handle is not None and _windows_available(windows_handle) == 0:
                trailing = b''
            else:
                try:
                    trailing = (_windows_read(windows_handle, 1, remaining()) if windows_handle is not None
                                else os.read(descriptor, 1))
                except (BlockingIOError, InterruptedError):
                    trailing = b''
            if trailing:
                raise ValueError('trailing worker frame data')
        return bytes(data[4:])
    finally:
        if owned:
            os.close(descriptor)


def _has_trailing_data(connection):
    """Distinguish actual queued bytes from the EOF readable after worker exit."""
    if os.name == 'nt':
        from multiprocessing.connection import PipeConnection  # type: ignore[attr-defined, unused-ignore]

        if isinstance(connection, PipeConnection):
            try:
                return _windows_available(connection.fileno()) > 0
            except OSError as exc:
                if getattr(exc, 'winerror', None) in (109, 233):
                    return False
                raise
    try:
        if not connection.poll(0):
            return False
        return bool(os.read(connection.fileno(), 1))
    except OSError as exc:
        if getattr(exc, 'winerror', None) in (109, 233):
            return False
        raise


def _stop(process, deadline):
    """Terminate, escalate to kill, and positively reap before returning.

    A final blocking join is used only after kill when the OS has not reaped a
    pathological child. Interrupts during cleanup trigger escalation rather than
    abandoning a live worker; failure still produces sanitized fail-closed evidence.
    """
    interrupted = False
    try:
        if not process.is_alive():
            process.join(0)
            return True
        try:
            process.terminate()
        except BaseException:
            interrupted = True
        try:
            process.join(max(0.0, deadline - time.monotonic()) / 2)
        except BaseException:
            interrupted = True
        if process.is_alive():
            kill = getattr(process, 'kill', None)
            if kill is None:
                raise _WorkerCleanupError('worker cleanup could not be completed')
            try:
                kill()
            except BaseException:
                interrupted = True
            try:
                process.join(max(0.0, deadline - time.monotonic()))
            except BaseException:
                interrupted = True
            if process.is_alive():
                try:
                    process.join()
                except BaseException:
                    interrupted = True
        if process.is_alive():
            raise _WorkerCleanupError('worker cleanup could not be completed')
        if interrupted:
            raise _WorkerCleanupError('worker cleanup was interrupted')
        return True
    except _WorkerCleanupError:
        raise
    except BaseException:
        raise _WorkerCleanupError('worker cleanup could not be completed') from None


def _close_endpoint(endpoint):
    if endpoint is not None:
        try:
            endpoint.close()
        except Exception:
            pass


def _run_hard(config, base_dir, timeout_seconds, mode, decoder, failed_report):
    """Shared spawned-worker deadline pipeline for experiment and lab evidence."""
    if (type(timeout_seconds) not in (int, float) or not math.isfinite(timeout_seconds)
            or not 0.001 <= timeout_seconds <= 600):
        raise ValueError('timeout_seconds must be finite and in [0.001, 600]')
    if timeout_seconds < _MIN_WORKER_TIMEOUT_SECONDS:
        return failed_report(config, base_dir, 'Hard deadline is too short for worker startup')
    started = time.monotonic()
    deadline = started + timeout_seconds
    # Reserve part of the outer budget for termination and reaping rather than
    # spending every last millisecond waiting for a report.
    work_deadline = deadline - min(0.25, timeout_seconds / 4)
    context = receiver = sender = process = None
    result = None
    failure = 'Hard worker did not produce a complete report'
    cleanup_failed = interrupted = False
    try:
        try:
            context = multiprocessing.get_context('spawn')
            receiver, sender = context.Pipe(duplex=False)
            process = context.Process(target=_worker_main, args=(sender, config, str(Path(base_dir).resolve()), mode))
        except Exception:
            failure = 'Hard worker could not be constructed'
        if process is not None:
            try:
                process.start()
            except Exception:
                failure = 'Hard worker could not start'
            else:
                assert sender is not None and receiver is not None
                sender.close()
                sender = None
                while result is None and time.monotonic() < work_deadline:
                    remaining = work_deadline - time.monotonic()
                    if receiver.poll(max(0.0, min(0.05, remaining))):
                        try:
                            payload = _recv_bytes(receiver, work_deadline)
                            if payload is None:
                                failure = 'Hard worker deadline exceeded during IPC'
                                break
                            report = decoder(payload)
                        except (EOFError, OSError, ValueError, TypeError, UnicodeError, RecursionError):
                            failure = 'Hard worker exited without a valid report'
                            break
                        process.join(max(0.0, deadline - time.monotonic()))
                        if not process.is_alive() and time.monotonic() < deadline:
                            if _has_trailing_data(receiver):
                                failure = 'Hard worker emitted trailing frame data'
                                break
                            result = report
                        else:
                            failure = 'Hard worker deadline exceeded during IPC or shutdown'
                            break
                    if not process.is_alive():
                        failure = 'Hard worker exited without a complete report'
                        break
                if result is None and time.monotonic() >= work_deadline:
                    failure = 'Hard worker deadline exceeded'
    except KeyboardInterrupt:
        interrupted = True
    except Exception:
        failure = 'Hard worker failed during observation'
    finally:
        for endpoint in (sender, receiver):
            try:
                _close_endpoint(endpoint)
            except BaseException as exc:
                if isinstance(exc, KeyboardInterrupt):
                    interrupted = True
                else:
                    cleanup_failed = True
        if process is not None:
            try:
                _stop(process, deadline)
                close = getattr(process, 'close', None)
                if close is not None:
                    close()
            except _WorkerCleanupError:
                cleanup_failed = True
            except Exception:
                cleanup_failed = True
    if interrupted:
        raise KeyboardInterrupt
    if cleanup_failed:
        failure = 'Hard worker cleanup could not be completed'
    return result if result is not None and not cleanup_failed else failed_report(config, base_dir, failure)


def run_experiment_hard(config: dict, *, base_dir: str | Path = '.', timeout_seconds=5.0) -> dict:
    """Run the full two-arm experiment in a spawned worker under an outer deadline."""
    config = validate_config(config)
    return _run_hard(config, base_dir, timeout_seconds, 'experiment', _decode_report, _failed_report)


def run_lab_hard(config: dict, *, base_dir: str | Path = '.', timeout_seconds=5.0) -> dict:
    """Run the multi-arm lab in a spawned worker under an outer deadline."""
    config = validate_lab_config(config)
    return _run_hard(config, base_dir, timeout_seconds, 'lab', _decode_lab_report, _failed_lab_report)
