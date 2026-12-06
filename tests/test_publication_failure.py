import ctypes
import hashlib
import multiprocessing
import os
import tempfile
import unittest
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path
from unittest.mock import patch

from planbench_sqlite import outputs

_GUARD_TEST_USER = 'guard-security-test-user'


def _publish_with_isolated_cache(temp_root, destination, text):
    with patch.object(outputs, '_guard_base', return_value=Path(temp_root)), \
            patch.object(outputs.getpass, 'getuser', return_value=_GUARD_TEST_USER):
        outputs.write_outputs([(destination, text)], force=False)


def _stat_with_uid(info, uid):
    fields = list(info)
    fields[4] = uid
    return os.stat_result(fields)


def _stat_with_inode(info, inode):
    fields = list(info)
    fields[1] = inode
    return os.stat_result(fields)


class PublicationFailureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.json_path = self.root / 'report.json'
        self.html_path = self.root / 'report.html'
        self.new_text = ['{"new": true}\n', '<h1>new</h1>\n']

    def fail_second_publication(self, operation):
        real_operation = operation
        calls = []

        def fail_once(source, destination):
            calls.append(Path(destination))
            if len(calls) == 2:
                raise PermissionError('injected second destination failure')
            return real_operation(source, destination)

        return fail_once

    def assert_no_transaction_files(self):
        leftovers = [p.name for p in self.root.iterdir()
                     if p.name.startswith('.planbench-') or '.planbench-recovery-' in p.name]
        self.assertEqual(leftovers, [])

    def test_link_then_temporary_unlink_failure_rolls_back_published_output(self):
        real_unlink = Path.unlink
        failed = []

        def fail_stage_unlink(path, *args, **kwargs):
            if '.planbench-stage-' in path.name and not failed:
                failed.append(True)
                raise PermissionError('injected stage unlink failure')
            return real_unlink(path, *args, **kwargs)

        with patch.object(Path, 'unlink', fail_stage_unlink):
            with self.assertRaises(PermissionError):
                outputs.write_outputs([(self.json_path, self.new_text[0])], force=False)
        self.assertFalse(self.json_path.exists())
        self.assert_no_transaction_files()

    def test_post_commit_backup_cleanup_failure_does_not_fail_publication(self):
        self.json_path.write_bytes(b'old report\n')
        real_unlink = Path.unlink

        def fail_backup_cleanup(path, *args, **kwargs):
            if '.planbench-recovery-' in path.name:
                raise PermissionError('injected post-commit cleanup failure')
            return real_unlink(path, *args, **kwargs)

        with patch.object(Path, 'unlink', fail_backup_cleanup):
            try:
                outputs.write_outputs([(self.json_path, self.new_text[0])], force=True)
            except Exception as exc:
                self.fail('post-commit cleanup failed the committed publication: ' + type(exc).__name__)
        self.assertEqual(self.json_path.read_bytes(), self.new_text[0].encode('utf-8'))

    def test_destination_identity_is_revalidated_before_replacement(self):
        original = b'old report\n'
        external = self.root / 'external.json'
        external.write_bytes(b'concurrent writer\n')
        self.json_path.write_bytes(original)
        real_replace = os.replace
        real_copy = outputs.shutil.copy2
        changed = []

        def copy_then_replace_concurrently(source, destination):
            result = real_copy(source, destination)
            if not changed:
                real_replace(external, self.json_path)
                changed.append(True)
            return result

        with patch.object(outputs.shutil, 'copy2', side_effect=copy_then_replace_concurrently):
            with self.assertRaises(OSError):
                outputs.write_outputs([(self.json_path, self.new_text[0])], force=True)
        self.assertEqual(self.json_path.read_bytes(), b'concurrent writer\n')
        self.assert_no_transaction_files()

    def test_rollback_never_restores_over_a_concurrently_replaced_file(self):
        original = b'old json\n'
        self.json_path.write_bytes(original)
        self.html_path.write_bytes(b'old html\n')
        external = self.root / 'external.json'
        external.write_bytes(b'concurrent writer\n')
        real_replace = os.replace
        calls = []

        def fail_second_after_concurrent_change(source, destination):
            calls.append(Path(destination))
            if len(calls) == 2:
                real_replace(external, self.json_path)
                raise PermissionError('injected second destination failure')
            return real_replace(source, destination)

        with patch.object(outputs.os, 'replace', side_effect=fail_second_after_concurrent_change):
            caught = None
            try:
                outputs.write_outputs([(self.json_path, self.new_text[0]),
                                       (self.html_path, self.new_text[1])], force=True)
            except Exception as exc:
                caught = exc
        self.assertIsInstance(caught, outputs.PublicationRollbackError)
        self.assertEqual(self.json_path.read_bytes(), b'concurrent writer\n')
        self.assertEqual(self.html_path.read_bytes(), b'old html\n')
        self.assertEqual(len(caught.recovery_backups), 1)
        self.assertEqual(caught.recovery_backups[0].read_bytes(), original)

    def test_backup_name_collision_is_rejected_before_any_publication(self):
        original = b'old report\n'
        collision = self.root / 'collision.bak'
        collision.write_bytes(b'collision must survive\n')
        self.json_path.write_bytes(original)
        real_mkstemp = outputs.tempfile.mkstemp
        reserved = []

        def colliding_mkstemp(*args, **kwargs):
            if kwargs.get('suffix') == '.bak':
                handle, name = real_mkstemp(*args, **kwargs)
                reserved.append(Path(name))
                return handle, str(collision)
            return real_mkstemp(*args, **kwargs)

        self.addCleanup(lambda: [path.unlink(missing_ok=True) for path in reserved])
        with patch.object(outputs.tempfile, 'mkstemp', side_effect=colliding_mkstemp):
            with self.assertRaises(OSError):
                outputs.write_outputs([(self.json_path, self.new_text[0])], force=True)
        self.assertEqual(collision.read_bytes(), b'collision must survive\n')
        self.assertEqual(self.json_path.read_bytes(), original)
        self.assertFalse(self.html_path.exists())

    def test_overlapping_destination_pairs_are_serialized_by_os_guard(self):
        self.json_path.write_bytes(b'old json\n')
        self.html_path.write_bytes(b'old html\n')
        real_replace = os.replace
        nested_errors = []
        attempted = []

        def try_overlapping_writer(source, destination):
            if Path(destination) == self.json_path and not attempted:
                attempted.append(True)
                try:
                    outputs.write_outputs([(self.html_path, 'nested writer\n')], force=True)
                except Exception as exc:
                    nested_errors.append(exc)
            return real_replace(source, destination)

        with patch.object(outputs.os, 'replace', side_effect=try_overlapping_writer):
            outputs.write_outputs([(self.json_path, self.new_text[0]),
                                   (self.html_path, self.new_text[1])], force=True)
        self.assertEqual(len(nested_errors), 1)
        self.assertIsInstance(nested_errors[0], OSError)
        self.assertEqual(self.json_path.read_bytes(), self.new_text[0].encode('utf-8'))
        self.assertEqual(self.html_path.read_bytes(), self.new_text[1].encode('utf-8'))
        outputs.write_outputs([(self.json_path, 'later writer\n')], force=True)
        self.assertEqual(self.json_path.read_text(), 'later writer\n')

    def test_force_replacement_restores_both_originals_after_second_failure(self):
        originals = [b'old json\n', b'old html\n']
        for path, data in zip((self.json_path, self.html_path), originals, strict=False):
            path.write_bytes(data)
        reports = [(self.json_path, self.new_text[0]), (self.html_path, self.new_text[1])]
        with patch.object(outputs.os, 'replace', side_effect=self.fail_second_publication(os.replace)):
            with self.assertRaises(PermissionError):
                outputs.write_outputs(reports, force=True)
        self.assertEqual(self.json_path.read_bytes(), originals[0])
        self.assertEqual(self.html_path.read_bytes(), originals[1])
        self.assert_no_transaction_files()

    def test_exclusive_creation_removes_both_new_files_after_second_failure(self):
        reports = [(self.json_path, self.new_text[0]), (self.html_path, self.new_text[1])]
        with patch.object(outputs.os, 'link', side_effect=self.fail_second_publication(os.link)):
            with self.assertRaises(PermissionError):
                outputs.write_outputs(reports, force=False)
        self.assertFalse(self.json_path.exists())
        self.assertFalse(self.html_path.exists())
        self.assert_no_transaction_files()

    def test_new_file_rollback_failure_is_not_reported_as_original_error(self):
        real_link = os.link
        real_unlink = Path.unlink

        def fail_second_link(source, destination):
            if Path(destination) == self.html_path:
                raise PermissionError('injected second destination failure')
            return real_link(source, destination)

        def fail_new_file_removal(path, *args, **kwargs):
            if path == self.json_path:
                raise PermissionError('injected new-file rollback failure')
            return real_unlink(path, *args, **kwargs)

        with patch.object(outputs.os, 'link', side_effect=fail_second_link), \
                patch.object(Path, 'unlink', fail_new_file_removal):
            with self.assertRaises(outputs.PublicationRollbackError) as caught:
                outputs.write_outputs([(self.json_path, self.new_text[0]),
                                       (self.html_path, self.new_text[1])], force=False)
        self.assertIn('rollback', str(caught.exception).lower())
        self.assertFalse(self.html_path.exists())
        self.assertEqual(caught.exception.recovery_backups, ())
        self.assert_no_transaction_files()

    def test_interrupt_after_replace_before_bookkeeping_preserves_recovery(self):
        original = b'old report\n'
        self.json_path.write_bytes(original)
        real_replace = os.replace
        interrupted = []

        def replace_then_interrupt(source, destination):
            real_replace(source, destination)
            if not interrupted:
                interrupted.append(True)
                raise KeyboardInterrupt()

        with patch.object(outputs.os, 'replace', side_effect=replace_then_interrupt):
            with self.assertRaises(KeyboardInterrupt):
                outputs.write_outputs([(self.json_path, self.new_text[0])], force=True)
        self.assertEqual(self.json_path.read_bytes(), original)
        self.assert_no_transaction_files()

    def test_interrupt_before_rollback_loop_preserves_all_recovery_backups(self):
        originals = [b'old json\n', b'old html\n']
        for path, data in zip((self.json_path, self.html_path), originals, strict=False):
            path.write_bytes(data)
        real_replace = os.replace
        real_identity = outputs._file_identity
        publication_calls = []
        failed = []
        identity_calls = []

        def fail_second_publication(source, destination):
            publication_calls.append(Path(destination))
            if len(publication_calls) == 2:
                failed.append(True)
                raise PermissionError('injected second destination failure')
            return real_replace(source, destination)

        def interrupt_during_reconciliation(path):
            if failed:
                identity_calls.append(True)
                if len(identity_calls) == 2:
                    raise KeyboardInterrupt()
            return real_identity(path)

        with patch.object(outputs.os, 'replace', side_effect=fail_second_publication), \
                patch.object(outputs, '_file_identity', side_effect=interrupt_during_reconciliation):
            with self.assertRaises(KeyboardInterrupt):
                outputs.write_outputs([(self.json_path, self.new_text[0]),
                                       (self.html_path, self.new_text[1])], force=True)
        backups = list(self.root.glob('*.planbench-recovery-*.bak'))
        self.assertEqual(len(backups), 2)
        self.assertEqual({path.read_bytes() for path in backups}, set(originals))
        self.assertEqual(self.json_path.read_bytes(), self.new_text[0].encode('utf-8'))
        self.assertEqual(self.html_path.read_bytes(), originals[1])

    def test_interrupted_rollback_preserves_recovery_backups(self):
        originals = [b'old json\n', b'old html\n']
        for path, data in zip((self.json_path, self.html_path), originals, strict=False):
            path.write_bytes(data)
        real_replace = os.replace
        publication_calls = []
        interrupted = []

        def fail_publication_then_interrupt_rollback(source, destination):
            source, destination = Path(source), Path(destination)
            if '.planbench-recovery-' not in source.name:
                publication_calls.append(destination)
                if len(publication_calls) == 2:
                    raise PermissionError('injected second destination failure')
            elif not interrupted:
                interrupted.append(True)
                raise KeyboardInterrupt()
            return real_replace(source, destination)

        with patch.object(outputs.os, 'replace', side_effect=fail_publication_then_interrupt_rollback):
            with self.assertRaises(KeyboardInterrupt):
                outputs.write_outputs([(self.json_path, self.new_text[0]),
                                       (self.html_path, self.new_text[1])], force=True)
        backups = list(self.root.glob('*.planbench-recovery-*.bak'))
        self.assertEqual(len(backups), 2)
        self.assertEqual({path.read_bytes() for path in backups}, set(originals))
        self.assertEqual(self.json_path.read_bytes(), self.new_text[0].encode('utf-8'))
        self.assertEqual(self.html_path.read_bytes(), originals[1])

    def test_post_commit_cleanup_interrupt_does_not_fail_committed_publication(self):
        self.json_path.write_bytes(b'old report\n')
        real_unlink = Path.unlink

        def interrupt_backup_cleanup(path, *args, **kwargs):
            if '.planbench-recovery-' in path.name:
                raise KeyboardInterrupt()
            return real_unlink(path, *args, **kwargs)

        with patch.object(Path, 'unlink', interrupt_backup_cleanup):
            outputs.write_outputs([(self.json_path, self.new_text[0])], force=True)
        self.assertEqual(self.json_path.read_bytes(), self.new_text[0].encode('utf-8'))

    def test_post_commit_guard_cleanup_interrupt_does_not_fail_publication(self):
        self.json_path.write_bytes(b'old report\n')
        with patch.object(outputs, '_unlock_guard', side_effect=KeyboardInterrupt()):
            outputs.write_outputs([(self.json_path, self.new_text[0])], force=True)
        self.assertEqual(self.json_path.read_bytes(), self.new_text[0].encode('utf-8'))

    def test_rollback_failure_retains_named_recovery_copy_and_raises(self):
        original = b'only original recovery copy\n'
        self.json_path.write_bytes(original)
        real_replace = os.replace

        def fail_second_and_rollback(source, destination):
            source, destination = Path(source), Path(destination)
            if destination == self.html_path:
                raise PermissionError('injected second destination failure')
            if '.planbench-recovery-' in source.name:
                raise PermissionError('injected rollback failure')
            return real_replace(source, destination)

        with patch.object(outputs.os, 'replace', side_effect=fail_second_and_rollback):
            with self.assertRaises(OSError) as caught:
                outputs.write_outputs([(self.json_path, self.new_text[0]),
                                       (self.html_path, self.new_text[1])], force=True)
        self.assertIn('recovery', str(caught.exception).lower())
        backups = list(self.root.glob('*.planbench-recovery-*.bak'))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), original)
        self.assertFalse(self.html_path.exists())


def _windows_checked(result):
    if not result:
        raise ctypes.WinError(ctypes.get_last_error())
    return result


def _windows_user_sid():
    """Read the real process-token SID without consulting production helpers."""
    class TokenUser(ctypes.Structure):
        _fields_ = [('sid', ctypes.POINTER(ctypes.c_byte)), ('attributes', wintypes.DWORD)]

    advapi = ctypes.WinDLL('advapi32', use_last_error=True)
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    advapi.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                        ctypes.POINTER(wintypes.HANDLE)]
    advapi.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                           wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    advapi.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p,
                                              ctypes.POINTER(ctypes.POINTER(ctypes.c_wchar))]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    token = wintypes.HANDLE()
    _windows_checked(advapi.OpenProcessToken(kernel.GetCurrentProcess(), 8, ctypes.byref(token)))
    try:
        size = wintypes.DWORD()
        advapi.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))
        buffer = ctypes.create_string_buffer(size.value)
        _windows_checked(advapi.GetTokenInformation(token, 1, buffer, size, ctypes.byref(size)))
        user = ctypes.cast(buffer, ctypes.POINTER(TokenUser)).contents
        text = ctypes.POINTER(ctypes.c_wchar)()
        _windows_checked(advapi.ConvertSidToStringSidW(user.sid, ctypes.byref(text)))
        try:
            return ctypes.wstring_at(text)
        finally:
            kernel.LocalFree(text)
    finally:
        kernel.CloseHandle(token)


def _windows_get_security(path):
    """Return real owner/DACL SDDL independently of the production parser."""
    advapi = ctypes.WinDLL('advapi32', use_last_error=True)
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    advapi.GetFileSecurityW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD,
                                        ctypes.c_void_p, wintypes.DWORD,
                                        ctypes.POINTER(wintypes.DWORD)]
    advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [
        ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
        ctypes.POINTER(ctypes.POINTER(ctypes.c_wchar)), ctypes.POINTER(wintypes.DWORD)]
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    size = wintypes.DWORD()
    advapi.GetFileSecurityW(str(path), 5, None, 0, ctypes.byref(size))
    descriptor = ctypes.create_string_buffer(size.value)
    _windows_checked(advapi.GetFileSecurityW(str(path), 5, descriptor, size, ctypes.byref(size)))
    text = ctypes.POINTER(ctypes.c_wchar)()
    _windows_checked(advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW(
        descriptor, 1, 5, ctypes.byref(text), None))
    try:
        return ctypes.wstring_at(text)
    finally:
        kernel.LocalFree(text)


def _windows_set_security(path, sddl):
    """Install a real protected DACL via native APIs, never icacls."""
    advapi = ctypes.WinDLL('advapi32', use_last_error=True)
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.DWORD)]
    advapi.SetFileSecurityW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p]
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    descriptor = ctypes.c_void_p()
    _windows_checked(advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        sddl, 1, ctypes.byref(descriptor), None))
    try:
        _windows_checked(advapi.SetFileSecurityW(str(path), 4, descriptor))
    finally:
        kernel.LocalFree(descriptor)


def _windows_private_dacl(user_sid):
    return (f'D:P(A;OICI;FA;;;{user_sid})(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)')


def _windows_unsafe_dacl(user_sid):
    return _windows_private_dacl(user_sid) + '(A;OICI;FA;;;WD)'


class WindowsGuardDescriptorParserTests(unittest.TestCase):
    def test_owner_and_dacl_validation_fails_closed(self):
        user = 'S-1-5-21-111-222-333-1001'
        private = f'D:P(A;OICI;FA;;;{user})(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)'
        outputs._validate_windows_security_descriptor(user, private, user)
        outputs._validate_windows_security_descriptor('S-1-5-32-544', private, user)
        outputs._validate_windows_security_descriptor('LA', private, user)
        outputs._validate_windows_security_descriptor('S-1-5-21-111-222-333-500', private, user)
        unsafe = [
            ('S-1-5-21-111-222-333-999', private, 'foreign owner'),
            ('S-1-5-21-111-222-333-501', private, 'foreign local user'),
            (user, None, 'null DACL grants everyone access'),
            (user, 'D:P(A;OICI;FA;;;WD)', 'Everyone write'),
            (user, 'D:P(A;OICI;GW;;;WD)', 'Everyone generic write'),
            (user, 'D:P(A;OICI;WA;;;WD)', 'Everyone write attributes'),
            (user, 'D:P(A;OICI;DE;;;WD)', 'Everyone delete'),
            (user, 'D:P(A;OICI;WO;;;WD)', 'Everyone ownership change'),
            (user, f'D:P(A;OICI;FA;;;{user})(D;OICI;FA;;;WD)', 'explicit deny'),
            (user, 'D:P(A;OICI;FA;;;WD)(A;;FA;;;XX)', 'unknown ACE type'),
            (user, 'D:P(A;OICI;FA;;;', 'truncated ACE'),
            (user, 'X:P(A;OICI;FA;;;WD)', 'missing DACL'),
        ]
        for owner, dacl, reason in unsafe:
            with self.subTest(reason=reason), self.assertRaises(OSError):
                outputs._validate_windows_security_descriptor(owner, dacl, user)
        # Read/execute access does not let another local user control lock names.
        outputs._validate_windows_security_descriptor(
            user, 'D:P(A;OICI;FA;;;LA)', user)
        outputs._validate_windows_security_descriptor(
            user, f'D:P(A;OICI;FA;;;{user})(A;OICI;GR;;;WD)(A;OICI;FA;;;SY)', user)


@unittest.skipUnless(os.name == 'nt', 'real Windows ownership and DACLs')
class WindowsGuardSecurityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.user_sid = _windows_user_sid()
        self.destination = self.root / 'report.json'

    def cache_paths(self, base):
        uid = str(os.getuid()) if hasattr(os, 'getuid') else 'windows'
        token = hashlib.sha256((uid + '\0' + _GUARD_TEST_USER + '\0guard-v2').encode('utf-8')).hexdigest()[:16]
        user_root = Path(base) / ('planbench-sqlite-' + token)
        return user_root, user_root / 'guards'

    @contextmanager
    def isolated_cache(self, base=None):
        with patch.object(outputs, '_guard_base', return_value=Path(str(base or self.root))), \
                patch.object(outputs.getpass, 'getuser', return_value=_GUARD_TEST_USER):
            yield

    def test_windows_guard_base_uses_private_local_app_data(self):
        with patch.dict(os.environ, {'LOCALAPPDATA': str(self.root)}):
            self.assertEqual(outputs._guard_base(), self.root / 'PlanBenchSQLite')

    def test_normally_created_cache_and_opened_lock_have_current_user_ownership(self):
        with self.isolated_cache():
            outputs.write_outputs([(self.destination, 'published\n')], force=False)
            user_root, cache = self.cache_paths(self.root)
            for path in (user_root, cache, *cache.glob('*.lock')):
                with self.subTest(path=path.name):
                    descriptor = _windows_get_security(path)
                    owner_section = descriptor.split('D:', 1)[0]
                    owner = owner_section[2:].split('G:', 1)[0]
                    dacl = 'D:' + descriptor.split('D:', 1)[1]
                    self.assertTrue(outputs._windows_trusted_owner(owner, self.user_sid))
                    outputs._validate_windows_security_descriptor(owner, dacl, self.user_sid)
            self.assertEqual(self.destination.read_text(), 'published\n')

    def test_precreated_cache_directory_with_untrusted_writable_dacl_is_rejected(self):
        for component in ('user_root', 'guards'):
            with self.subTest(component=component):
                base = self.root / component
                base.mkdir()
                user_root, cache = self.cache_paths(base)
                user_root.mkdir()
                _windows_set_security(user_root, 'O:' + self.user_sid + _windows_private_dacl(self.user_sid))
                cache.mkdir()
                target = user_root if component == 'user_root' else cache
                _windows_set_security(target, 'O:' + self.user_sid + _windows_unsafe_dacl(self.user_sid))
                destination = base / 'report.json'
                with self.isolated_cache(base), self.assertRaises(OSError):
                    outputs.write_outputs([(destination, 'must not publish\n')], force=False)
                self.assertFalse(destination.exists())

    def test_precreated_lock_with_untrusted_writable_dacl_is_rejected_before_staging(self):
        with self.isolated_cache():
            user_root, cache = self.cache_paths(self.root)
            user_root.mkdir()
            _windows_set_security(user_root, 'O:' + self.user_sid + _windows_private_dacl(self.user_sid))
            cache.mkdir()
            _windows_set_security(cache, 'O:' + self.user_sid + _windows_private_dacl(self.user_sid))
            lock = cache / '00.lock'
            lock.write_bytes(b'')
            _windows_set_security(lock, 'O:' + self.user_sid + _windows_unsafe_dacl(self.user_sid))
            with patch.object(outputs, '_GUARD_SLOTS', 1), self.assertRaises(OSError):
                outputs.write_outputs([(self.destination, 'must not publish\n')], force=False)
            self.assertEqual(lock.read_bytes(), b'')
            self.assertFalse(self.destination.exists())
            self.assertEqual(list(self.root.glob('.planbench-stage-*')), [])

    def test_opened_guard_directory_cannot_be_renamed_during_transaction(self):
        with self.isolated_cache():
            with outputs._destination_guard([self.destination]):
                _, cache = self.cache_paths(self.root)
                with self.assertRaises(OSError):
                    cache.rename(self.root / 'renamed-guards')


class PublicationGuardSecurityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.destination = self.root / 'report.json'

    def cache_paths(self, base=None, uid=None):
        base = self.root if base is None else Path(base)
        if uid is None:
            try:
                uid = os.getuid()
            except AttributeError:
                uid = 'windows'
        token = hashlib.sha256((str(uid) + '\0' + _GUARD_TEST_USER + '\0guard-v2').encode('utf-8')).hexdigest()[:16]
        user_root = base / ('planbench-sqlite-' + token)
        return user_root, user_root / 'guards'

    @contextmanager
    def isolated_cache(self, base=None):
        base = self.root if base is None else Path(base)
        with patch.object(outputs, '_guard_base', return_value=Path(str(base))), \
                patch.object(outputs.getpass, 'getuser', return_value=_GUARD_TEST_USER):
            yield

    def make_private_cache(self, base=None, uid=None):
        user_root, cache = self.cache_paths(base, uid)
        user_root.mkdir(mode=0o700)
        cache.mkdir(mode=0o700)
        return user_root, cache

    @unittest.skipUnless(os.name != 'nt', 'POSIX directory permission bits')
    def test_world_writable_precreated_guard_ancestor_is_rejected(self):
        for component in ('user_root', 'guards'):
            with self.subTest(component=component):
                base = self.root / component
                base.mkdir()
                user_root, cache = self.cache_paths(base)
                user_root.mkdir(mode=0o700)
                cache.mkdir(mode=0o700)
                (user_root if component == 'user_root' else cache).chmod(0o777)
                with self.isolated_cache(base), self.assertRaises(OSError):
                    outputs.write_outputs([(base / 'report.json', 'must not publish\n')], force=False)
                self.assertFalse((base / 'report.json').exists())

    def test_symlinked_guard_ancestor_is_rejected(self):
        base = self.root / 'base'
        base.mkdir()
        external = self.root / 'external'
        external.mkdir()
        user_root, cache = self.cache_paths(base)
        try:
            user_root.symlink_to(external, target_is_directory=True)
        except (NotImplementedError, OSError) as exc:
            self.skipTest('directory symlinks unavailable: ' + type(exc).__name__)
        with self.isolated_cache(base), self.assertRaises(OSError):
            outputs.write_outputs([(self.destination, 'must not publish\n')], force=False)
        self.assertFalse(self.destination.exists())
        self.assertFalse(cache.exists())

    def test_foreign_owned_guard_root_is_rejected_with_simulated_owner(self):
        current_uid = os.getuid() if hasattr(os, 'getuid') else 0
        user_root, cache = self.make_private_cache(uid=current_uid)
        real_lstat = Path.lstat

        def foreign_owned_root(path, *args, **kwargs):
            info = real_lstat(path, *args, **kwargs)
            if path == cache:
                return _stat_with_uid(info, current_uid + 1)
            return info

        with self.isolated_cache(), \
                patch.object(outputs.os, 'getuid', return_value=current_uid, create=True), \
                patch.object(Path, 'lstat', foreign_owned_root), self.assertRaises(OSError):
            outputs.write_outputs([(self.destination, 'must not publish\n')], force=False)
        self.assertFalse(self.destination.exists())

    def test_symlinked_lock_file_is_rejected_without_touching_target(self):
        with self.isolated_cache():
            user_root, cache = self.make_private_cache()
            target = self.root / 'lock-target'
            target.write_bytes(b'untouched lock target\n')
            lock = cache / '00.lock'
            try:
                lock.symlink_to(target)
            except (NotImplementedError, OSError) as exc:
                self.skipTest('file symlinks unavailable: ' + type(exc).__name__)
            with patch.object(outputs, '_GUARD_SLOTS', 1), self.assertRaises(OSError):
                outputs.write_outputs([(self.destination, 'must not publish\n')], force=False)
        self.assertEqual(target.read_bytes(), b'untouched lock target\n')
        self.assertFalse(self.destination.exists())

    @unittest.skipUnless(os.name != 'nt', 'POSIX file permission bits')
    def test_world_writable_precreated_lock_file_is_rejected(self):
        with self.isolated_cache():
            user_root, cache = self.make_private_cache()
            lock = cache / '00.lock'
            lock.write_bytes(b'\0')
            lock.chmod(0o666)
            with patch.object(outputs, '_GUARD_SLOTS', 1), self.assertRaises(OSError):
                outputs.write_outputs([(self.destination, 'must not publish\n')], force=False)
        self.assertFalse(self.destination.exists())

    def test_foreign_owned_opened_lock_is_rejected_with_simulated_owner(self):
        current_uid = os.getuid() if hasattr(os, 'getuid') else 0
        with self.isolated_cache():
            self.make_private_cache(uid=current_uid)
            real_fstat = os.fstat

            def foreign_owned_lock(descriptor):
                info = real_fstat(descriptor)
                return _stat_with_uid(info, current_uid + 1)

            with patch.object(outputs, '_GUARD_SLOTS', 1), \
                    patch.object(outputs.os, 'getuid', return_value=current_uid, create=True), \
                    patch.object(outputs.os, 'fstat', side_effect=foreign_owned_lock), \
                    self.assertRaises(OSError):
                with outputs._destination_guard([self.destination]):
                    pass
        self.assertFalse(self.destination.exists())

    def test_opened_lock_identity_must_match_its_directory_entry(self):
        with self.isolated_cache():
            self.make_private_cache()
            real_fstat = os.fstat

            def replaced_lock_identity(descriptor):
                info = real_fstat(descriptor)
                return _stat_with_inode(info, info.st_ino + 1)

            with patch.object(outputs, '_GUARD_SLOTS', 1), \
                    patch.object(outputs.os, 'fstat', side_effect=replaced_lock_identity), \
                    self.assertRaises(OSError):
                with outputs._destination_guard([self.destination]):
                    pass
        self.assertFalse(self.destination.exists())

    @unittest.skipUnless(hasattr(os, 'mkfifo'), 'POSIX named pipes')
    def test_precreated_named_pipe_lock_is_rejected(self):
        with self.isolated_cache():
            user_root, cache = self.make_private_cache()
            os.mkfifo(cache / '00.lock', 0o600)
            with patch.object(outputs, '_GUARD_SLOTS', 1), self.assertRaises(OSError):
                outputs.write_outputs([(self.destination, 'must not publish\n')], force=False)
        self.assertFalse(self.destination.exists())

    def test_concurrent_processes_publish_independent_reports(self):
        destinations = []
        slots = set()
        for index in range(outputs._GUARD_SLOTS):
            destination = self.root / f'concurrent-{index}.json'
            identity = os.path.normcase(str(destination.resolve()))
            key = 'destination\0' + identity
            slot = int.from_bytes(hashlib.sha256(key.encode('utf-8')).digest()[:8], 'big') % outputs._GUARD_SLOTS
            if slot not in slots:
                destinations.append(destination)
                slots.add(slot)
                if len(destinations) == 2:
                    break
        self.assertEqual(len(destinations), 2)
        context = multiprocessing.get_context('spawn')
        processes = [context.Process(target=_publish_with_isolated_cache,
                                     args=(str(self.root), str(path), f'writer {index}\n'))
                     for index, path in enumerate(destinations)]
        try:
            for process in processes:
                process.start()
            for process in processes:
                process.join(15)
                self.assertFalse(process.is_alive(), 'concurrent publisher did not finish')
                self.assertEqual(process.exitcode, 0, 'concurrent publisher failed')
        finally:
            for process in processes:
                if process.is_alive():
                    process.terminate()
            for process in processes:
                process.join(5)
                process.close()
        for index, destination in enumerate(destinations):
            self.assertEqual(destination.read_text(), f'writer {index}\n')


if __name__ == '__main__':
    unittest.main()
