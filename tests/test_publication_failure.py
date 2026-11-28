import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from planbench_sqlite import outputs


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
        for path, data in zip((self.json_path, self.html_path), originals):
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
        for path, data in zip((self.json_path, self.html_path), originals):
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
        for path, data in zip((self.json_path, self.html_path), originals):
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


if __name__ == '__main__':
    unittest.main()
