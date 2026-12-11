"""The help text must name the tool and show a command that actually runs.

A --help screen is the first thing a reader types. If its example is stale, the reader
finds out instead of us, so the first example is executed here.
"""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODULE = 'planbench_sqlite'
PROG = 'planbench-sqlite'


def run(args, cwd):
    env = dict(os.environ, PYTHONPATH=str(ROOT / 'src'), PYTHONIOENCODING='utf-8')
    return subprocess.run([sys.executable, '-m', MODULE, *args], cwd=cwd, env=env,
                          capture_output=True, text=True, encoding='utf-8', timeout=120)


class HelpTests(unittest.TestCase):
    def test_help_shows_a_runnable_example(self):
        help_text = run(['--help'], ROOT)
        self.assertEqual(help_text.returncode, 0, help_text.stderr)
        self.assertIn('usage: ' + PROG, help_text.stdout)
        self.assertIn('examples:', help_text.stdout)
        example = next(line.strip() for line in help_text.stdout.splitlines()
                       if line.strip().startswith(PROG + ' '))
        parts = example.split()[1:]
        with tempfile.TemporaryDirectory() as tmp:
            ran = run(parts, tmp)
            self.assertEqual(ran.returncode, 0, ran.stderr)


if __name__ == '__main__':
    unittest.main()
