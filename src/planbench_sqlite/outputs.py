"""Shared fail-closed destination checks and transactional report publication."""
from contextlib import contextmanager
import errno
import getpass
import hashlib
import os
from pathlib import Path, PureWindowsPath
import shutil
import stat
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


class PublicationConflictError(OSError):
    """A destination changed after preflight; no concurrent data is overwritten."""


class PublicationBusyError(OSError):
    """Another cooperating writer owns an overlapping destination guard."""


_GUARD_SLOTS = 256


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


def _canonical_identity(path):
    return os.path.normcase(str(Path(path).resolve()))


def _validate_guard_metadata(info, *, directory):
    expected_type = stat.S_ISDIR if directory else stat.S_ISREG
    if not expected_type(info.st_mode):
        raise OSError('Report publication guard cache is unavailable')
    if os.name != 'nt' and stat.S_IMODE(info.st_mode) & 0o022:
        raise OSError('Report publication guard cache is unavailable')
    if hasattr(os, 'getuid') and hasattr(info, 'st_uid') and info.st_uid != os.getuid():
        raise OSError('Report publication guard cache is unavailable')


def _guard_cache():
    user = getpass.getuser()
    try:
        uid = str(os.getuid())
    except AttributeError:
        uid = 'windows'
    token = hashlib.sha256((uid + '\0' + user).encode('utf-8')).hexdigest()[:16]
    user_root = Path(tempfile.gettempdir()) / ('planbench-sqlite-' + token)
    root = user_root / 'guards'
    user_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    _validate_guard_metadata(user_root.lstat(), directory=True)
    root.mkdir(mode=0o700, exist_ok=True)
    _validate_guard_metadata(root.lstat(), directory=True)
    return root


def _lock_guard(descriptor):
    if os.name == 'nt':
        import msvcrt

        os.lseek(descriptor, 0, os.SEEK_SET)
        msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock_guard(descriptor):
    if os.name == 'nt':
        import msvcrt

        os.lseek(descriptor, 0, os.SEEK_SET)
        msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(descriptor, fcntl.LOCK_UN)


@contextmanager
def _destination_guard(destinations):
    """Acquire fixed per-user OS locks for each destination and the output pair.

    Locks are released by the OS if a writer dies. Hash-slot collisions can
    serialize unrelated writers but can never permit overlapping publication.
    """
    destinations = [Path(path) for path in destinations]
    canonical = sorted((_canonical_identity(path), path) for path in destinations)
    identities = [identity for identity, path in canonical]
    keys = ['destination\0' + identity for identity in identities]
    for identity, path in canonical:
        inode = _file_identity(path)
        if inode is not None:
            keys.append(f'inode\0{identity}\0{inode[0]}:{inode[1]}')
    if len(identities) > 1:
        keys.append('pair\0' + '\0'.join(identities))
    slots = sorted({int.from_bytes(hashlib.sha256(key.encode('utf-8')).digest()[:8], 'big')
                    % _GUARD_SLOTS for key in keys})
    cache = _guard_cache()
    acquired = []
    try:
        for slot in slots:
            path = cache / f'{slot:02x}.lock'
            flags = os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0)
            descriptor = os.open(path, flags, 0o600)
            try:
                opened = os.fstat(descriptor)
                _validate_guard_metadata(opened, directory=False)
                try:
                    current = path.lstat()
                except OSError:
                    raise OSError('Report publication guard cache is unavailable') from None
                if ((opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino)
                        or not stat.S_ISREG(current.st_mode)):
                    raise OSError('Report publication guard cache is unavailable')
                if opened.st_size == 0:
                    os.write(descriptor, b'\0')
                try:
                    _lock_guard(descriptor)
                except OSError as exc:
                    if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                        raise PublicationBusyError(
                            'Report destinations are being published by another writer') from None
                    raise
            except BaseException:
                try:
                    os.close(descriptor)
                except OSError:
                    pass
                raise
            acquired.append(descriptor)
        yield
    finally:
        for descriptor in reversed(acquired):
            try:
                _unlock_guard(descriptor)
            except BaseException:
                pass
            finally:
                try:
                    os.close(descriptor)
                except BaseException:
                    pass


def _file_identity(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise PublicationConflictError('Report destination is not an ordinary file')
    return info.st_dev, info.st_ino


def _require_identity(path, expected):
    if _file_identity(path) != expected:
        raise PublicationConflictError('Report destination changed during publication')


def _reserve_backup(destination):
    handle, name = tempfile.mkstemp(prefix='planbench.planbench-recovery-', suffix='.bak',
                                    dir=destination.parent)
    backup = Path(name)
    try:
        reserved = os.fstat(handle)
        current = backup.lstat()
        if (not stat.S_ISREG(current.st_mode)
                or (reserved.st_dev, reserved.st_ino) != (current.st_dev, current.st_ino)):
            raise OSError('Report backup name reservation collided')
        return backup, handle
    except BaseException:
        os.close(handle)
        raise


def _best_effort_unlink(path):
    if path is not None:
        try:
            path.unlink(missing_ok=True)
        except BaseException:
            pass


def _write_outputs_guarded(outputs, force):
    records = []
    preserve_backups = False
    try:
        # Stage every output and reserve every backup before publishing any
        # destination. No destination is touched during this preflight.
        for destination, text in outputs:
            destination = Path(destination)
            record = {'temporary': None, 'temporary_identity': None, 'destination': destination,
                      'original_identity': _file_identity(destination), 'backup': None,
                      'backup_identity': None, 'published_identity': None, 'published': False}
            records.append(record)
            handle, name = tempfile.mkstemp(prefix='.planbench-stage-', suffix='.tmp',
                                            dir=destination.parent)
            temporary = Path(name)
            record['temporary'] = temporary
            record['temporary_identity'] = _file_identity(temporary)
            with os.fdopen(handle, 'w', encoding='utf-8', newline='\n') as stream:
                stream.write(text)
        for record in records:
            destination = record['destination']
            _require_identity(destination, record['original_identity'])
            if record['original_identity'] is not None:
                backup, handle = _reserve_backup(destination)
                record['backup'] = backup
                os.close(handle)
                shutil.copy2(destination, backup)
                record['backup_identity'] = _file_identity(backup)
        for record in records:
            _require_identity(record['destination'], record['original_identity'])
            if record['backup'] is not None:
                _require_identity(record['backup'], record['backup_identity'])
        for record in records:
            temporary, destination = record['temporary'], record['destination']
            _require_identity(destination, record['original_identity'])
            _require_identity(temporary, record['temporary_identity'])
            if record['backup'] is not None:
                _require_identity(record['backup'], record['backup_identity'])
            try:
                if force:
                    os.replace(temporary, destination)
                else:
                    os.link(temporary, destination)
                    # The destination is committed as soon as the hard link
                    # exists, even if removing the staging name then fails.
                    record['published'] = True
                    record['published_identity'] = record['temporary_identity']
                    temporary.unlink()
                    continue
            except BaseException:
                # Some filesystems/wrappers can report an error after the
                # atomic operation succeeded. Track that inode for rollback.
                if _file_identity(destination) == record['temporary_identity']:
                    record['published'] = True
                    record['published_identity'] = record['temporary_identity']
                raise
            record['published'] = True
            record['published_identity'] = record['temporary_identity']
    except BaseException as publication_error:
        recovery = []
        rollback_failed = False
        preserve_backups = True
        for record in reversed(records):
            if (not record['published'] and record['temporary_identity'] is not None
                    and _file_identity(record['destination']) == record['temporary_identity']):
                record['published'] = True
                record['published_identity'] = record['temporary_identity']
        for record in reversed(records):
            if not record['published']:
                continue
            try:
                # Never unlink or restore over a file installed by another
                # writer after this transaction published its own inode.
                _require_identity(record['destination'], record['published_identity'])
                if record['backup'] is None:
                    record['destination'].unlink()
                else:
                    _require_identity(record['backup'], record['backup_identity'])
                    os.replace(record['backup'], record['destination'])
                    record['backup'] = None
            except OSError:
                rollback_failed = True
                if record['backup'] is not None:
                    recovery.append(record['backup'])
            except BaseException:
                preserve_backups = True
                if record['backup'] is not None:
                    recovery.append(record['backup'])
                raise
        if rollback_failed:
            preserve_backups = True
            raise PublicationRollbackError(recovery) from publication_error
        preserve_backups = False
        raise
    finally:
        for record in records:
            _best_effort_unlink(record['temporary'])
            if record['backup'] is not None and not preserve_backups:
                _best_effort_unlink(record['backup'])


def write_outputs(outputs, force):
    """Stage and back up every output, then publish in order with rollback.

    Ordinary failures restore all previous destinations byte-for-byte or remove
    newly created files. Destination identities are revalidated before every
    replacement and rollback, and overlapping cooperating writers are excluded
    by fixed per-user OS-backed guards. If restoration itself fails, named
    recovery backups are retained and PublicationRollbackError is raised. This
    is not crash atomicity or protection from a hostile writer bypassing guards.
    """
    outputs = list(outputs)
    if not outputs:
        return
    with _destination_guard([destination for destination, text in outputs]):
        _write_outputs_guarded(outputs, force)
