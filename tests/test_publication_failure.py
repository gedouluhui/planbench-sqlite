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
