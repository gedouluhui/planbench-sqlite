"""Hard process deadline around the trusted in-process SQLite experiment.

The worker is not a security sandbox. The parent bounds startup observation,
IPC and shutdown; it never performs a blocking receive or join past the outer
deadline. Process scheduling and kernel I/O are still controlled by the OS.
"""
from __future__ import annotations

import json
import math
import multiprocessing
from pathlib import Path
import time

from .engine import _run_validated, new_report
from .engine_config import validate_config

_MAX_REPORT_BYTES = 4 * 1024 * 1024
# Synchronous process creation cannot itself be interrupted. Very small budgets
# therefore fail closed instead of risking a worker that outlives its deadline.
_MIN_WORKER_TIMEOUT_SECONDS = 0.1


def _worker_main(connection, config, base_dir):
    """Top-level spawn target: return bounded schema JSON or no report at all."""
    try:
        report = _run_validated(config, base_dir)
        payload = json.dumps(report, ensure_ascii=False, allow_nan=False,
                             separators=(',', ':')).encode('utf-8')
        if len(payload) <= _MAX_REPORT_BYTES:
            connection.send_bytes(payload)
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


def _valid_report(value):
    return (type(value) is dict and value.get('schema_version') == 1
            and value.get('status') in ('equivalent', 'different', 'inconclusive')
            and type(value.get('source')) is dict
            and 'snapshot_bytes' in value['source']
            and type(value.get('equality')) is dict
            and all(type(value.get(label)) is dict and 'status' in value[label]
                    for label in ('baseline', 'candidate')))


def _stop(process, deadline):
    """Terminate, escalate to kill if available, and use only remaining time."""
    if not process.is_alive():
        process.join(0)
        return True
    process.terminate()
    remaining = max(0.0, deadline - time.monotonic())
    process.join(remaining / 2)
    if process.is_alive():
        kill = getattr(process, 'kill', None)
        if kill is not None:
            kill()
            process.join(max(0.0, deadline - time.monotonic()))
    return not process.is_alive()


def run_experiment_hard(config: dict, *, base_dir: str | Path = '.', timeout_seconds=5.0) -> dict:
    """Run the full experiment in a spawned worker under an outer deadline.

    Invalid configuration or deadline raises ValueError before spawning. Worker
    startup, IPC and process-reaping delays consume the same deadline. Expiry,
    early exit, malformed IPC or startup failure returns schema-1 inconclusive
    evidence with both incomplete arms marked ``limit``.
    """
    config = validate_config(config)
    if (type(timeout_seconds) not in (int, float) or not math.isfinite(timeout_seconds)
            or not 0.001 <= timeout_seconds <= 600):
        raise ValueError('timeout_seconds must be finite and in [0.001, 600]')
    if timeout_seconds < _MIN_WORKER_TIMEOUT_SECONDS:
        return _failed_report(config, base_dir, 'Hard deadline is too short for worker startup')
    started = time.monotonic()
    deadline = started + timeout_seconds
    # Reserve part of the outer budget for termination and reaping rather than
    # spending every last millisecond waiting for a report.
    work_deadline = deadline - min(0.25, timeout_seconds / 4)
    context = multiprocessing.get_context('spawn')
    receiver, sender = context.Pipe(duplex=False)
    process = context.Process(target=_worker_main, args=(sender, config, str(Path(base_dir).resolve())))
    failure = 'Hard worker did not produce a complete report'
    try:
        try:
            process.start()
        except (OSError, ValueError, RuntimeError):
            return _failed_report(config, base_dir, 'Hard worker could not start')
        sender.close()
        while time.monotonic() < work_deadline:
            remaining = work_deadline - time.monotonic()
            if receiver.poll(max(0.0, min(0.05, remaining))):
                try:
                    payload = receiver.recv_bytes()
                    if len(payload) > _MAX_REPORT_BYTES:
                        raise ValueError('oversized worker report')
                    report = json.loads(payload.decode('utf-8'))
                    if not _valid_report(report):
                        raise ValueError('malformed worker report')
                except (EOFError, OSError, ValueError, TypeError, UnicodeError):
                    failure = 'Hard worker exited without a valid report'
                    break
                process.join(max(0.0, deadline - time.monotonic()))
                if not process.is_alive() and time.monotonic() < deadline:
                    return report
                failure = 'Hard worker deadline exceeded during IPC or shutdown'
                break
            if not process.is_alive():
                failure = 'Hard worker exited without a complete report'
                break
        if time.monotonic() >= work_deadline:
            failure = 'Hard worker deadline exceeded'
        _stop(process, deadline)
        return _failed_report(config, base_dir, failure)
    except KeyboardInterrupt:
        _stop(process, max(deadline, time.monotonic() + 0.25))
        raise
    finally:
        receiver.close()
        sender.close()
        close = getattr(process, 'close', None)
        if close is not None and not process.is_alive():
            close()
