"""Multi-arm index-recipe lab on independent clones of one SQLite snapshot."""
import json
import os
import platform
import sqlite3
from contextlib import closing
from pathlib import Path

from . import __version__
from .difference import describe_difference
from .engine import (
    BudgetExceeded,
    Unsupported,
    _backup,
    _Budget,
    _check_schema,
    _empty_arm,
    _execute,
    _harden,
)
from .engine_config import validate_config
from .engine_values import results_equal


def _json_value(value):
    try:
        json.dumps(value, ensure_ascii=False, allow_nan=False).encode('utf-8')
        return True
    except (TypeError, ValueError, OverflowError, RecursionError):
        return False


def validate_lab_config(config):
    """Validate the shared lab input while retaining every invalid recipe."""
    if type(config) is not dict or set(config) - {
        'schema_version', 'title', 'database', 'sql', 'parameters', 'comparison', 'indexes', 'limits'
    }:
        raise ValueError('Lab must be an object with supported keys')
    if type(config.get('schema_version')) is not int or config['schema_version'] != 1:
        raise ValueError('schema_version must be integer 1')
    indexes = config.get('indexes', [])
    if type(indexes) is not list or len(indexes) > 32:
        raise ValueError('Lab indexes must be a list of at most 32 recipes')
    arm = {'sql': config.get('sql'), 'parameters': config.get('parameters', [])}
    probe = validate_config({
        'schema_version': 1,
        'title': config.get('title', 'SQLite index recipe lab'),
        'database': config.get('database'),
        'baseline': arm,
        'candidate': arm,
        'comparison': config.get('comparison', 'multiset'),
        'limits': config.get('limits', {}),
    })
    recipes = []
    for index in indexes:
        try:
            validated = validate_config({
                'schema_version': 1, 'title': 'Index recipe', 'database': 'unused.sqlite',
                'baseline': {'sql': 'SELECT 1'},
                'candidate': {'sql': 'SELECT 1', 'indexes': [index]},
            })['candidate']['indexes'][0]
            recipes.append({'definition': validated, 'recipe': validated, 'error': None})
        except (ValueError, TypeError, OverflowError, RecursionError) as exc:
            recipes.append({
                'definition': None,
                'recipe': index if _json_value(index) else None,
                'error': 'Invalid index recipe (' + type(exc).__name__ + ')',
            })
    return {
        'schema_version': 1,
        'title': probe['title'],
        'database': probe['database'],
        'sql': probe['baseline']['sql'],
        'parameters': probe['baseline']['parameters'],
        'comparison': probe['comparison'],
        'limits': probe['limits'],
        'indexes': recipes,
    }


def _new_report(config, path):
    return {
        'schema_version': 1,
        'kind': 'lab',
        'title': config['title'],
        'status': 'inconclusive',
        'comparison': config['comparison'],
        'parameter_count': len(config['parameters']),
        'environment': {
            'python': platform.python_version(),
            'sqlite': sqlite3.sqlite_version,
            'tool_version': __version__,
            'comparison_contract': 'typed-rows/v1',
        },
        'source': {'database': path.name, 'snapshot_bytes': None},
        'limits': config['limits'],
        'counts': {'total': len(config['indexes']), 'equivalent': 0, 'different': 0, 'inconclusive': 0},
        'arms': [],
        'notes': [
            'Every supplied recipe has one ordered arm, including invalid recipes.',
            'The baseline and every candidate use a fresh clone of the same backup snapshot.',
            'Equality uses exact typed rows, schemas, multiplicity and requested order; fingerprints are diagnostic only.',
            'Any incomplete candidate makes the lab inconclusive; otherwise any difference makes it different.',
            'No timing-based winner or index recommendation is selected. Plans and counters are observations only.',
            'SQL and identifiers remain visible; result rows and bound parameter values are omitted.',
        ],
    }


def _record(identifier, label, arm, status, *, recipe=None, difference=None, reason=None):
    return {
        'id': identifier,
        'label': label,
        'execution': 'complete' if arm['status'] == 'complete' else arm['status'],
        'status': status,
        'recipe': recipe,
        'reason': reason,
        'arm': arm,
        'difference': difference,
    }


def _lab_status(records):
    if not records or records[0]['execution'] != 'complete':
        return 'inconclusive'
    candidates = records[1:]
    if not candidates:
        return 'equivalent'
    if any(item['status'] == 'inconclusive' for item in candidates):
        return 'inconclusive'
    if any(item['status'] == 'different' for item in candidates):
        return 'different'
    return 'equivalent'


def run_lab(config: dict, *, base_dir: str | Path = '.') -> dict:
    """Run a baseline and each index recipe on a fresh clone of one snapshot."""
    config = validate_lab_config(config)
    return _run_lab_validated(config, base_dir)


def _run_lab_validated(config, base_dir):
    path = (Path(base_dir) / config['database']).resolve()
    report = _new_report(config, path)
    arm_input = {'sql': config['sql'], 'parameters': list(config['parameters']), 'indexes': []}
    try:
        if not path.is_file():
            raise Unsupported('Source database does not exist as a regular file')
        if path.stat().st_size > config['limits']['max_database_bytes']:
            raise BudgetExceeded('Source database file exceeds byte budget')
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True,
                                     timeout=min(1.0, config['limits']['timeout_seconds']),
                                     cached_statements=0)) as source:
            with closing(sqlite3.connect(':memory:', cached_statements=0)) as snapshot:
                _harden(source)
                report['source']['snapshot_bytes'] = _backup(source, snapshot, config['limits'])
                _harden(snapshot)
                _check_schema(snapshot)
                with closing(sqlite3.connect(':memory:', cached_statements=0)) as con:
                    _backup(snapshot, con, config['limits'])
                    _harden(con)
                    baseline, baseline_rows = _execute(con, arm_input, config['limits'], config['comparison'])
                baseline_record = _record(
                    'baseline', 'Baseline', baseline, 'baseline',
                    reason='Baseline completed' if baseline['status'] == 'complete' else baseline['error'],
                )
                report['arms'].append(baseline_record)
                for number, entry in enumerate(config['indexes'], 1):
                    identifier = 'index-' + str(number).zfill(2)
                    candidate_input = {'sql': config['sql'], 'parameters': list(config['parameters']), 'indexes': []}
                    if entry['error']:
                        candidate = _empty_arm(candidate_input)
                        candidate.update(status='blocked', error=entry['error'])
                        candidate_rows = []
                        difference = None
                        equal = None
                        reason = entry['error']
                    else:
                        candidate_input['indexes'] = [entry['definition']]
                        with closing(sqlite3.connect(':memory:', cached_statements=0)) as con:
                            _backup(snapshot, con, config['limits'])
                            _harden(con)
                            candidate, candidate_rows = _execute(con, candidate_input, config['limits'], config['comparison'])
                        difference = None
                        equal = None
                        reason = 'Candidate completed' if candidate['status'] == 'complete' else candidate['error']
                        if baseline['status'] == candidate['status'] == 'complete':
                            comparison_budget = _Budget(config['limits'])
                            schema_equal = baseline['columns'] == candidate['columns']
                            equal = schema_equal and results_equal(
                                baseline_rows, candidate_rows, config['comparison']
                            )
                            comparison_budget.check()
                            difference = describe_difference(
                                baseline_rows, candidate_rows, baseline['columns'], candidate['columns'],
                                config['comparison'], comparison_budget.check,
                            )
                            comparison_budget.check()
                            reason = ('Schemas and typed rows match for this snapshot' if equal else
                                      'Result column names/count differ' if not schema_equal else
                                      'Typed row values, multiplicity or required order differ')
                    status = 'inconclusive' if equal is None else 'equivalent' if equal else 'different'
                    label = (entry['definition']['name'] if entry['definition'] else 'Invalid recipe ' + str(number))
                    report['arms'].append(_record(
                        identifier, label, candidate, status, recipe=entry['recipe'],
                        difference=difference, reason=reason,
                    ))
    except (Unsupported, BudgetExceeded, sqlite3.Error, OSError) as exc:
        status = 'limit' if isinstance(exc, BudgetExceeded) else 'blocked'
        message = str(exc) if isinstance(exc, (Unsupported, BudgetExceeded)) else 'Source snapshot could not be read (' + type(exc).__name__ + ')'
        if not report['arms']:
            failed = _empty_arm(arm_input)
            failed.update(status=status, error=message)
            report['arms'].append(_record('baseline', 'Baseline', failed, 'baseline', reason=message))
        for number, entry in enumerate(config['indexes'], 1):
            if len(report['arms']) <= number:
                failed = _empty_arm({'sql': config['sql'], 'parameters': list(config['parameters']), 'indexes': []})
                failed.update(status=status, error=message)
                label = entry['definition']['name'] if entry['definition'] else 'Invalid recipe ' + str(number)
                report['arms'].append(_record('index-' + str(number).zfill(2), label, failed, 'inconclusive',
                                              recipe=entry['recipe'], reason=message))
    candidates = report['arms'][1:]
    report['counts'].update({state: sum(item['status'] == state for item in candidates)
                             for state in ('equivalent', 'different', 'inconclusive')})
    report['status'] = _lab_status(report['arms'])
    return report


def write_lab_suite(config: dict, report: dict, directory: str | Path, *, base_dir: str | Path = '.') -> Path:
    """Write standard schema-1 cases and a suite manifest for every lab recipe."""
    normalized = validate_lab_config(config)
    if not normalized['indexes']:
        raise ValueError('A reusable lab suite requires at least one index recipe')
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=False)
    source = (Path(base_dir) / normalized['database']).resolve()
    try:
        # Both sides must be resolved: mixing a resolved source with an unresolved
        # directory yields a relative path that walks through a symlink twice
        # (macOS /var -> /private/var produced `.../private/private/var/...`).
        relative_database = os.path.relpath(source, Path(directory).resolve())
    except ValueError:
        relative_database = str(source)
    entries = []
    for number, entry in enumerate(normalized['indexes'], 1):
        identifier = 'index-' + str(number).zfill(2)
        case = {
            'schema_version': 1,
            'title': normalized['title'] + ' / ' + identifier,
            'database': relative_database,
            'baseline': {'sql': normalized['sql'], 'parameters': list(normalized['parameters'])},
            'candidate': {
                'sql': normalized['sql'],
                'parameters': list(normalized['parameters']),
                'indexes': [entry['recipe']],
            },
            'comparison': normalized['comparison'],
            'limits': dict(normalized['limits']),
        }
        path = directory / (identifier + '.json')
        with path.open('x', encoding='utf-8', newline='\n') as stream:
            json.dump(case, stream, indent=2, ensure_ascii=False, allow_nan=False)
            stream.write('\n')
        entries.append({'id': identifier, 'case': path.name})
    timeout = min(600.0, max(30.0, normalized['limits']['timeout_seconds'] * (len(entries) + 1)))
    manifest = directory / 'lab-suite.json'
    suite = {'suite_version': 1, 'title': normalized['title'] + ' / reusable lab suite',
             'timeout_seconds': timeout, 'cases': entries}
    with manifest.open('x', encoding='utf-8', newline='\n') as stream:
        json.dump(suite, stream, indent=2, ensure_ascii=False, allow_nan=False)
        stream.write('\n')
    return manifest
