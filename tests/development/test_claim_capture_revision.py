"""capture_claim only adds a new claim, so a stale evolution revision is applied to the current state like Core captures."""
from tempfile import TemporaryDirectory
import unittest

from core import Core
from evolution import Evolution
from fixtures import synthetic_workspace
from store import Conflict


class ClaimCaptureRevisionTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(); self.addCleanup(temp.cleanup)
        root = synthetic_workspace(temp.name, "claim-capture-revision")
        core = Core(root, writable=True)
        saved = core.capture_input(operation_id='input', title='Fictional orchard note', input_type='observation',
                                   content='The fictional orchard has four pear trees and two apple trees.\n',
                                   author='Fixture source', captured='2026-12-03', coverage='full',
                                   tags=['fixture'], expected_revision=core.discover()['revision'])
        self.source = {'source_id': saved['result']['source_id'], 'revision': saved['revision'], 'locator': 'line 1'}
        self.evolution = Evolution(root, writable=True)

    def rev(self):
        return self.evolution.discover_evolution(include_details=False)['revision']

    def test_second_capture_at_the_same_revision_is_saved(self):
        rev = self.rev()
        first = self.evolution.capture_claim('op-pears', 'orchard', 'pear', 'trees', 4, [self.source], rev)
        second = self.evolution.capture_claim('op-apples', 'orchard', 'apple', 'trees', 2, [self.source], rev)
        self.assertNotEqual(first['result']['claim_id'], second['result']['claim_id'])
        found = self.evolution.query_domain('orchard')
        self.assertEqual(sorted(c['claim_id'] for c in found['matches'] + found['provisional']),
                         sorted([first['result']['claim_id'], second['result']['claim_id']]))
        # A retry with the original operation ID still replays rather than duplicating.
        again = self.evolution.capture_claim('op-apples', 'orchard', 'apple', 'trees', 2, [self.source], rev)
        self.assertEqual(again['result']['claim_id'], second['result']['claim_id'])

    def test_changes_to_existing_state_stay_strict(self):
        rev = self.rev()
        self.evolution.capture_claim('op-pears', 'orchard', 'pear', 'trees', 4, [self.source], rev)
        with self.assertRaisesRegex(Conflict, 'Workspace revision changed'):
            self.evolution.nominate_domain('op-nominate', 'orchard', 'fixture: stale nomination', rev)


if __name__ == '__main__':
    unittest.main()
