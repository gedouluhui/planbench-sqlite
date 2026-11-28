"""Shared fail-closed destination checks and transactional report publication."""
import os
from pathlib import Path, PureWindowsPath
import shutil
import tempfile

from .inputs import InputError
from .suite import paths_alias


class PublicationRollbackError(OSError):
    """Publication failed and at least one original needs manual recovery."""

    def __init__(self, recovery_backups):
        self.recovery_backups = tuple(recovery_backups)
        paths = ', '.join(str(path) for path in self.recovery_backups)
        detail = ('; recovery backups retained: ' + paths) if paths else '; inspect destinations manually'
        super().__init__('Report publication rollback failed' + detail)


def check_outputs(paths, protected, force):
    for index, path in enumerate(paths):
        if os.name == 'nt':
            for part in path.parts:
                if part == path.anchor or part in ('.', '..'):
                    continue
                if part.endswith(('.', ' ')) or ':' in part or PureWindowsPath(part).is_reserved():
                    raise InputError('Ambiguous or reserved Windows output path component')
        if any(paths_alias(path, source) for source in protected):
            raise InputError('Output would overwrite an input database, sidecar or case file')
        if any(paths_alias(path, other) for other in paths[:index]):
            raise InputError('JSON and HTML outputs must be distinct files')
        if not path.parent.is_dir():
            raise InputError('Output parent directory does not exist')
        if path.is_symlink():
            raise InputError('Refusing a symbolic-link output')
        if path.exists() and (not force or not path.is_file()):
            raise InputError('Output exists; use --force only for an ordinary report file')


def write_outputs(outputs, force):
    """Stage and back up every output, then publish in order with rollback.

    Ordinary failures restore all previous destinations byte-for-byte or remove
    newly created files. If restoration itself fails, named recovery backups are
    retained and PublicationRollbackError is raised. This is not crash atomicity.
    """
    records = []
    preserve_backups = False
    try:
        for destination, text in outputs:
            destination = Path(destination)
            handle, name = tempfile.mkstemp(prefix='.planbench-stage-', suffix='.tmp', dir=destination.parent)
            temporary = Path(name)
            record = {'temporary': temporary, 'destination': destination,
                      'backup': None, 'published': False}
            records.append(record)
            with os.fdopen(handle, 'w', encoding='utf-8', newline='\n') as stream:
                stream.write(text)
        for record in records:
            destination = record['destination']
            if destination.exists():
                handle, name = tempfile.mkstemp(
                    prefix=destination.name + '.planbench-recovery-', suffix='.bak',
                    dir=destination.parent)
                backup = Path(name)
                os.close(handle)
                record['backup'] = backup
                shutil.copy2(destination, backup)
        for record in records:
            temporary, destination = record['temporary'], record['destination']
            if force:
                os.replace(temporary, destination)
            else:
                os.link(temporary, destination)
                temporary.unlink()
            record['published'] = True
    except BaseException as publication_error:
        recovery = []
        rollback_failed = False
        for record in reversed(records):
            if not record['published']:
                continue
            try:
                if record['backup'] is None:
                    record['destination'].unlink()
                else:
                    os.replace(record['backup'], record['destination'])
                    record['backup'] = None
            except OSError:
                rollback_failed = True
                if record['backup'] is not None:
                    recovery.append(record['backup'])
        if rollback_failed:
            preserve_backups = True
            raise PublicationRollbackError(recovery) from publication_error
        raise
    finally:
        for record in records:
            record['temporary'].unlink(missing_ok=True)
            if record['backup'] is not None and not preserve_backups:
                record['backup'].unlink(missing_ok=True)
