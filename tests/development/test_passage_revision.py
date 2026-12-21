"""A claim's evidence binding expands with get_input_passage at the revision the claim cites."""
from tempfile import TemporaryDirectory
import unittest

from core import Core
from evolution import Evolution
from fixtures import synthetic_workspace


class PassageRevisionTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.root = synthetic_workspace(temp.name, "passage-revision")
        self.core = Core(self.root, writable=True)
        saved = self.core.capture_input(operation_id='input', title='Fictional pantry note', input_type='observation',
                                        content='The fictional pantry holds three jars of plum jam.\n',
                                        author='Fixture source', captured='2026-12-03', coverage='full',
                                        tags=['fixture'], expected_revision=self.rev())
        self.source, self.captured = saved['result']['source_id'], saved['revision']
        self.core.capture_input(operation_id='later', title='Fictional shed note', input_type='observation',
                                content='The fictional shed holds a rake.\n', author='Fixture source',
                                captured='2026-12-04', coverage='full', tags=['fixture'], expected_revision=self.rev())

    def rev(self):
        return self.core.discover()['revision']

    def test_a_claim_cited_at_a_later_revision_expands_at_that_revision(self):
        later = self.rev()
        self.assertNotEqual(later, self.captured)
        evolution = Evolution(self.root, writable=True)
        claim = evolution.capture_claim('op-claim', 'pantry', 'plum-jam', 'jars', 3,
                                        [{'source_id': self.source, 'revision': later, 'locator': 'line 1'}],
                                        evolution.discover_evolution(include_details=False)['revision'])
        self.assertIn('claim_id', claim['result'])
        passage = self.core.get_input_passage(self.source, later, 1, 1)
        self.assertIn('three jars', passage['content'])
        self.assertEqual(passage['status'], 'available')

    def test_the_capture_revision_still_expands(self):
        passage = self.core.get_input_passage(self.source, self.captured, 1, 1)
        self.assertEqual(passage['revision'], self.captured)

    def test_a_revision_before_the_capture_is_refused_with_the_revision_to_pass(self):
        with self.assertRaises(ValueError) as caught:
            self.core.get_input_passage(self.source, self.core.store._initial_revision(), 1, 1)
        self.assertIn('expansion.revision', str(caught.exception))

    def test_a_revision_outside_the_workspace_is_refused_with_the_revision_to_pass(self):
        with self.assertRaises(ValueError) as caught:
            self.core.get_input_passage(self.source, '0' * 40, 1, 1)
        self.assertIn('expansion.revision', str(caught.exception))


if __name__ == '__main__':
    unittest.main()
