from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / '.github' / 'workflows' / 'ci.yml'


class CiWorkflowTests(unittest.TestCase):
    def test_release_tags_trigger_ci(self):
        text = WORKFLOW.read_text(encoding='utf-8')
        self.assertIn("tags: ['v*']", text)

    def test_ci_runs_million_row_ecommerce_lab_and_generated_suite(self):
        text = WORKFLOW.read_text(encoding='utf-8')
        self.assertIn('make_ecommerce_fixture.py', text)
        self.assertIn('planbench_sqlite lab', text)
        self.assertIn('lab-cases/lab-suite.json', text)
        self.assertIn('DEFAULT_ORDERS = 1_000_000', (ROOT / 'scripts' / 'make_ecommerce_fixture.py').read_text(encoding='utf-8'))


if __name__ == '__main__':
    unittest.main()
