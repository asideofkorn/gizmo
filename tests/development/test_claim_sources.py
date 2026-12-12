"""A Core record can cite a claim saved with capture_claim by its claim ID."""
from tempfile import TemporaryDirectory
import unittest

from core import Core
from evolution import Evolution
from fixtures import synthetic_workspace


class ClaimSourceTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.root = synthetic_workspace(temp.name, "claim-sources")
        self.core = Core(self.root, writable=True)
        saved = self.core.capture_input(operation_id='input', title='Fictional pantry note', input_type='observation',
                                        content='The fictional pantry holds three jars of plum jam.\n',
                                        author='Fixture source', captured='2026-12-03', coverage='full',
                                        tags=['fixture'], expected_revision=self.core.discover()['revision'])
        source = {'source_id': saved['result']['source_id'], 'revision': saved['revision'], 'locator': 'line 1'}
        evolution = Evolution(self.root, writable=True)
        rev = evolution.discover_evolution(include_details=False)['revision']
        self.claim_id = evolution.capture_claim('op-claim', 'pantry', 'plum-jam', 'jars', 3, [source], rev)['result']['claim_id']

    def test_observation_cites_claim_id(self):
        receipt = self.core.capture_observation('obs', 'pantry', 'plum-jam', 'One jar was opened.',
                                                [self.claim_id], self.core.discover()['revision'])
        self.assertEqual(receipt['result']['sources'], [self.claim_id])

    def test_unknown_claim_id_is_still_refused(self):
        with self.assertRaisesRegex(ValueError, 'Unresolved source reference.*claim'):
            self.core.capture_observation('obs', 'pantry', 'plum-jam', 'One jar was opened.',
                                          ['cl-' + '0' * 24], self.core.discover()['revision'])


if __name__ == '__main__':
    unittest.main()
