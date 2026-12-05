"""Shared fail-closed destination checks and transactional report publication."""
import errno
import getpass
import hashlib
import os
import re
import shutil
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath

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


# Windows security descriptors are read only through native APIs. In
# particular, neither ownership nor write access can be inferred from mode
# bits, and localized permission tools are not part of the runtime.
_WINDOWS_OWNER_SECURITY_INFORMATION = 0x01
_WINDOWS_DACL_SECURITY_INFORMATION = 0x04
_WINDOWS_SE_FILE_OBJECT = 1
_WINDOWS_FILE_ATTRIBUTE_DIRECTORY = 0x10
_WINDOWS_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_WINDOWS_READ_CONTROL = 0x20000
_WINDOWS_FILE_READ_ATTRIBUTES = 0x80
_WINDOWS_GENERIC_READ = 0x80000000
_WINDOWS_GENERIC_WRITE = 0x40000000
_WINDOWS_FILE_SHARE_READ = 0x01
_WINDOWS_FILE_SHARE_WRITE = 0x02
_WINDOWS_OPEN_EXISTING = 3
_WINDOWS_OPEN_ALWAYS = 4
_WINDOWS_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
_WINDOWS_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
_WINDOWS_ERROR_ALREADY_EXISTS = 183
_WINDOWS_SDDL_REVISION_1 = 1
_WINDOWS_TRUSTED_SIDS = frozenset({'S-1-5-18', 'S-1-5-32-544', 'SY', 'BA', 'LA'})
# Any untrusted principal able to alter data, names, attributes or ownership
# can redirect the lock namespace. Read/execute access is not sufficient.
_WINDOWS_WRITE_RIGHTS = frozenset({
    'WD', 'AD', 'WA', 'DE', 'WO', 'DC', 'LC', 'SW', 'RP', 'WP', 'DT',
    'LO', 'CR', 'SD', 'FA', 'FW', 'GW', 'GX', 'KA', 'KR', 'KW',
})
_WINDOWS_RIGHT_BITS = {
    'WD': 0x00000002, 'AD': 0x00000004, 'WA': 0x00000100,
    'DE': 0x00010000, 'WO': 0x00080000, 'DC': 0x00000040,
    'LC': 0x00000001, 'SW': 0x00000008, 'RP': 0x00000002,
    'WP': 0x00000004, 'DT': 0x00000040, 'LO': 0x00000001,
    'CR': 0x00010000, 'SD': 0x00000040, 'RC': 0x00020000,
    'S': 0x00100000, 'AS': 0x01000000, 'MA': 0x02000000,
    'GR': 0x80000000, 'GW': 0x40000000, 'GX': 0x20000000,
    'FR': 0x00120089, 'FW': 0x00120116, 'FX': 0x001200A0,
    'FA': 0x001F01FF, 'KA': 0x000F01FF, 'KR': 0x00020019,
    'KW': 0x00020006,
}


def _windows_trusted_owner(owner, user_sid):
    if type(owner) is not str:
        return False
    if owner in {user_sid, *_WINDOWS_TRUSTED_SIDS}:
        return True
    return re.fullmatch(r'S-1-5-21-[0-9]+-[0-9]+-[0-9]+-(?:500|512)', owner) is not None


def _windows_unavailable():
    return OSError('Report publication guard cache is unavailable')


def _windows_ace_mask(rights):
    if not rights or len(rights) > 256:
        raise _windows_unavailable()
    mask = 0
    for right in rights.upper().split(','):
        if right in _WINDOWS_RIGHT_BITS:
            mask |= _WINDOWS_RIGHT_BITS[right]
        elif re.fullmatch(r'0[xX][0-9a-fA-F]+|[0-9a-fA-F]+', right):
            mask |= int(right, 16)
        else:
            raise _windows_unavailable()
    if mask > 0xFFFFFFFF:
        raise _windows_unavailable()
    return mask


def _validate_windows_security_descriptor(owner, dacl, user_sid):
    """Fail closed unless the owner is this user and the effective DACL is safe.

    Protected DACLs are required so a shared parent cannot later inject new
    inherited write access. Only allow ACEs are accepted. The process user,
    LocalSystem and Builtin Administrators may have full access; other trustees
    may only read/execute. Privileged users are outside the local-user threat
    model because Windows allows them to take ownership and bypass locks.
    """
    if (type(owner) is not str or type(dacl) is not str or type(user_sid) is not str
            or not _windows_trusted_owner(owner, user_sid)
            or not dacl.startswith('D:P') or len(dacl) > 65536):
        trusted_owner = _windows_trusted_owner(owner, user_sid)
        dacl_prefix = dacl[:8] if type(dacl) is str else None
        owner_rid = owner.rsplit('-', 1)[-1] if type(owner) is str else None
        raise OSError('Report publication guard cache is unavailable '
                      f'(owner_trusted={trusted_owner}, owner_rid={owner_rid!r}, dacl_prefix={dacl_prefix!r})')
    # The owner section ends at the DACL; reject unexpected/multiple sections.
    if dacl.count('D:') != 1 or dacl[3:].lstrip().startswith('(') is False:
        raise _windows_unavailable()
    body = dacl[3:]
    if body.startswith('('):
        if not body.endswith(')'):
            raise _windows_unavailable()
        aces = re.findall(r'\([^()]*\)', body)
        if ''.join(aces) != body:
            raise _windows_unavailable()
    elif body:
        raise _windows_unavailable()
    else:
        aces = []
    for ace in aces:
        fields = ace[1:-1].split(';')
        if len(fields) != 6:
            raise _windows_unavailable()
        ace_type, flags, rights, object_guid, inherit_guid, trustee = fields
        if (ace_type != 'A' or object_guid or inherit_guid or not trustee
                or not re.fullmatch(r'[OCIG]{0,4}', flags)):
            raise _windows_unavailable()
        mask = _windows_ace_mask(rights)
        if trustee not in {user_sid, *_WINDOWS_TRUSTED_SIDS}:
            if any(mask & _WINDOWS_RIGHT_BITS[right] for right in _WINDOWS_WRITE_RIGHTS):
                raise _windows_unavailable()
        # A user-owned cache must remain writable by the process user. An
        # empty/read-only DACL otherwise fails at the actual open, but reject it
        # here as an unsafe lock namespace rather than relying on that detail.
        if not any(item[1:-1].split(';')[-1] in {user_sid, 'LA'} and
                   any(_windows_ace_mask(item[1:-1].split(';')[2]) & _WINDOWS_RIGHT_BITS[right]
                       for right in _WINDOWS_WRITE_RIGHTS)
                   for item in aces):
            raise _windows_unavailable()


def _windows_advapi():
    import ctypes
    from ctypes import wintypes

    api = ctypes.WinDLL('advapi32', use_last_error=True)  # type: ignore[attr-defined, unused-ignore]
    api.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                     ctypes.POINTER(wintypes.HANDLE)]
    api.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                        wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    api.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p,
                                           ctypes.POINTER(ctypes.POINTER(ctypes.c_wchar))]
    api.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.DWORD)]
    api.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [
        ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
        ctypes.POINTER(ctypes.POINTER(ctypes.c_wchar)), ctypes.POINTER(wintypes.DWORD)]
    api.GetSecurityInfo.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.DWORD,
                                    ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
                                    ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
                                    ctypes.POINTER(ctypes.c_void_p)]
    return api


def _windows_user_sid():
    import ctypes
    from ctypes import wintypes

    class TokenUser(ctypes.Structure):
        _fields_ = [('sid', ctypes.POINTER(ctypes.c_byte)), ('attributes', wintypes.DWORD)]

    api = _windows_advapi()
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)  # type: ignore[attr-defined, unused-ignore]
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    token = wintypes.HANDLE()
    if not api.OpenProcessToken(kernel.GetCurrentProcess(), 8, ctypes.byref(token)):
        raise _windows_unavailable()
    try:
        needed = wintypes.DWORD()
        api.GetTokenInformation(token, 1, None, 0, ctypes.byref(needed))
        if not needed.value:
            raise _windows_unavailable()
        buffer = ctypes.create_string_buffer(needed.value)
        if not api.GetTokenInformation(token, 1, buffer, needed, ctypes.byref(needed)):
            raise _windows_unavailable()
        sid = ctypes.cast(buffer, ctypes.POINTER(TokenUser)).contents.sid
        text = ctypes.POINTER(ctypes.c_wchar)()
        if not api.ConvertSidToStringSidW(sid, ctypes.byref(text)):
            raise _windows_unavailable()
        try:
            return ctypes.wstring_at(text)
        finally:
            kernel.LocalFree(text)
    finally:
        kernel.CloseHandle(token)


def _windows_private_security_attributes(user_sid):
    import ctypes
    from ctypes import wintypes

    class SecurityAttributes(ctypes.Structure):
        _fields_ = [('length', wintypes.DWORD), ('descriptor', ctypes.c_void_p),
                    ('inherit', wintypes.BOOL)]

    api = _windows_advapi()
    sddl = (f'O:{user_sid}D:P(A;OICI;FA;;;{user_sid})'
            '(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)')
    descriptor = ctypes.c_void_p()
    if not api.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl, _WINDOWS_SDDL_REVISION_1, ctypes.byref(descriptor), None):
        raise _windows_unavailable()
    return api, descriptor, SecurityAttributes(ctypes.sizeof(SecurityAttributes), descriptor, False)


def _windows_create_private_directory(path):
    import ctypes
    from ctypes import wintypes

    api, descriptor, attributes = _windows_private_security_attributes(_windows_user_sid())
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)  # type: ignore[attr-defined, unused-ignore]
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.CreateDirectoryW.argtypes = [wintypes.LPCWSTR, ctypes.c_void_p]
    kernel.CreateDirectoryW.restype = wintypes.BOOL
    try:
        if kernel.CreateDirectoryW(str(path), ctypes.byref(attributes)):
            return
        error = ctypes.get_last_error()  # type: ignore[attr-defined, unused-ignore]
        if error != _WINDOWS_ERROR_ALREADY_EXISTS:
            raise _windows_unavailable()
    finally:
        kernel.LocalFree(descriptor)


def _windows_handle_security(handle):
    import ctypes

    api = _windows_advapi()
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)  # type: ignore[attr-defined, unused-ignore]
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    owner = ctypes.c_void_p()
    descriptor = ctypes.c_void_p()
    error = api.GetSecurityInfo(handle, _WINDOWS_SE_FILE_OBJECT,
                                _WINDOWS_OWNER_SECURITY_INFORMATION | _WINDOWS_DACL_SECURITY_INFORMATION,
                                ctypes.byref(owner), None, None, None, ctypes.byref(descriptor))
    if error or not owner.value or not descriptor.value:
        raise _windows_unavailable()
    try:
        text = ctypes.POINTER(ctypes.c_wchar)()
        if not api.ConvertSecurityDescriptorToStringSecurityDescriptorW(
                descriptor, _WINDOWS_SDDL_REVISION_1,
                _WINDOWS_OWNER_SECURITY_INFORMATION | _WINDOWS_DACL_SECURITY_INFORMATION,
                ctypes.byref(text), None):
            raise _windows_unavailable()
        try:
            sddl = ctypes.wstring_at(text)
        finally:
            kernel.LocalFree(text)
        prefix, marker, dacl = sddl.partition('D:')
        owner_sid = prefix.removeprefix('O:').split('G:', 1)[0]
        if not marker or not prefix.startswith('O:'):
            raise _windows_unavailable()
        _validate_windows_security_descriptor(owner_sid, 'D:' + dacl, _windows_user_sid())
    finally:
        kernel.LocalFree(descriptor)


def _windows_open_directory(path):
    import ctypes

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)  # type: ignore[attr-defined, unused-ignore]
    kernel.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32,
                                   ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32,
                                   ctypes.c_void_p]
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    # No FILE_SHARE_DELETE: retain the namespace object for the transaction.
    handle = kernel.CreateFileW(str(path), _WINDOWS_READ_CONTROL | _WINDOWS_FILE_READ_ATTRIBUTES,
                                _WINDOWS_FILE_SHARE_READ | _WINDOWS_FILE_SHARE_WRITE, None,
                                _WINDOWS_OPEN_EXISTING,
                                _WINDOWS_FILE_FLAG_BACKUP_SEMANTICS | _WINDOWS_FILE_FLAG_OPEN_REPARSE_POINT,
                                None)
    if handle == ctypes.c_void_p(-1).value:
        raise _windows_unavailable()
    try:
        info = _windows_handle_info(handle)
        _validate_guard_metadata(path.lstat(), directory=True)
        _windows_require_identity(path, info, directory=True)
        return handle, info
    except BaseException:
        kernel.CloseHandle(handle)
        raise


def _windows_handle_info(handle):
    import ctypes
    from ctypes import wintypes

    class FileTime(ctypes.Structure):
        _fields_ = [('low', wintypes.DWORD), ('high', wintypes.DWORD)]

    class Information(ctypes.Structure):
        _fields_ = [('attributes', wintypes.DWORD), ('creation', FileTime),
                    ('access', FileTime), ('write', FileTime),
                    ('volume', wintypes.DWORD), ('size_high', wintypes.DWORD),
                    ('size_low', wintypes.DWORD), ('links', wintypes.DWORD),
                    ('index_high', wintypes.DWORD), ('index_low', wintypes.DWORD)]

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)  # type: ignore[attr-defined, unused-ignore]
    kernel.GetFileInformationByHandle.argtypes = [ctypes.c_void_p, ctypes.POINTER(Information)]
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    info = Information()
    if not kernel.GetFileInformationByHandle(handle, ctypes.byref(info)):
        raise _windows_unavailable()
    if info.attributes & _WINDOWS_FILE_ATTRIBUTE_REPARSE_POINT:
        raise _windows_unavailable()
    _windows_handle_security(handle)
    return info


def _windows_require_identity(path, info, *, directory):
    current = path.lstat()
    _validate_guard_metadata(current, directory=directory)
    if (bool(info.attributes & _WINDOWS_FILE_ATTRIBUTE_DIRECTORY) != directory
            or ((info.index_high << 32) | info.index_low) != current.st_ino):
        raise _windows_unavailable()


def _open_windows_lock(path):
    import ctypes
    import msvcrt

    api, security_descriptor, attributes = _windows_private_security_attributes(_windows_user_sid())
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)  # type: ignore[attr-defined, unused-ignore]
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32,
                                   ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32,
                                   ctypes.c_void_p]
    kernel.CreateFileW.restype = ctypes.c_void_p
    handle = None
    try:
        handle = kernel.CreateFileW(str(path), _WINDOWS_GENERIC_READ | _WINDOWS_GENERIC_WRITE,
                                 _WINDOWS_FILE_SHARE_READ | _WINDOWS_FILE_SHARE_WRITE,
                                 ctypes.byref(attributes), _WINDOWS_OPEN_ALWAYS, 0x80 |
                                 _WINDOWS_FILE_FLAG_OPEN_REPARSE_POINT, None)
        if handle == ctypes.c_void_p(-1).value:
            raise _windows_unavailable()
        info = _windows_handle_info(handle)
        _windows_require_identity(path, info, directory=False)
        try:
            descriptor = msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_NOINHERIT)  # type: ignore[attr-defined, unused-ignore]
        except BaseException:
            raise
        handle = None  # The CRT descriptor now owns and retains the native handle.
        _validate_guard_metadata(os.fstat(descriptor), directory=False)
        return descriptor
    finally:
        if handle is not None:
            kernel.CloseHandle(handle)
        kernel.LocalFree(security_descriptor)


def _guard_base():
    if os.name == 'nt':
        local = os.environ.get('LOCALAPPDATA')
        base = Path(local) if local else Path.home() / 'AppData' / 'Local'
        return base / 'PlanBenchSQLite'
    return Path(tempfile.gettempdir())


@contextmanager
def _guard_cache():
    user = getpass.getuser()
    try:
        uid = str(os.getuid())  # type: ignore[attr-defined, unused-ignore]  # POSIX-only attribute
    except AttributeError:
        uid = 'windows'
    token = hashlib.sha256((uid + '\0' + user + '\0guard-v2').encode('utf-8')).hexdigest()[:16]
    base = _guard_base()
    user_root = base / ('planbench-sqlite-' + token)
    root = user_root / 'guards'
    if os.name == 'nt':
        import ctypes

        if not base.exists():
            _windows_create_private_directory(base)
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)  # type: ignore[attr-defined, unused-ignore]
        kernel.CloseHandle.argtypes = [ctypes.c_void_p]
        handles = []
        try:
            for path in (user_root, root):
                _windows_create_private_directory(path)
                handle, info = _windows_open_directory(path)
                handles.append(handle)
            yield root
        finally:
            for handle in reversed(handles):
                try:
                    kernel.CloseHandle(handle)
                except BaseException:
                    pass
        return
    user_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    _validate_guard_metadata(user_root.lstat(), directory=True)
    root.mkdir(mode=0o700, exist_ok=True)
    _validate_guard_metadata(root.lstat(), directory=True)
    yield root


def _lock_guard(descriptor):
    if os.name == 'nt':
        import msvcrt

        os.lseek(descriptor, 0, os.SEEK_SET)
        msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined, unused-ignore]
    else:
        import fcntl

        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)  # type: ignore[attr-defined, unused-ignore]


def _unlock_guard(descriptor):
    if os.name == 'nt':
        import msvcrt

        os.lseek(descriptor, 0, os.SEEK_SET)
        msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined, unused-ignore]
    else:
        import fcntl

        fcntl.flock(descriptor, fcntl.LOCK_UN)  # type: ignore[attr-defined, unused-ignore]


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
    with _guard_cache() as cache:
        acquired = []
        try:
            for slot in slots:
                path = cache / f'{slot:02x}.lock'
                if os.name == 'nt':
                    descriptor = _open_windows_lock(path)
                else:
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
