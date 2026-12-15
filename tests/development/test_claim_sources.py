"""A claim ID is not a source: the refusal names the inputs behind the claim, so withdrawal still finds every record."""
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
                                        tags=['fixture'], expected_revision=self.rev())
        self.input_id = saved['result']['source_id']
        source = {'source_id': self.input_id, 'revision': saved['revision'], 'locator': 'line 1'}
        evolution = Evolution(self.root, writable=True)
        rev = evolution.discover_evolution(include_details=False)['revision']
        self.claim_id = evolution.capture_claim('op-claim', 'pantry', 'plum-jam', 'jars', 3, [source], rev)['result']['claim_id']

    def rev(self):
        return self.core.discover()['revision']

    def observe(self, op, source):
        return self.core.capture_observation(op, 'pantry', 'plum-jam', 'One jar was opened.', [source], self.rev())

    def test_refusal_names_the_input_and_that_input_works(self):
        with self.assertRaisesRegex(ValueError, f'is a claim ID, not a source.*such as {self.input_id}'):
            self.observe('obs', self.claim_id)
        self.assertEqual(self.observe('obs', self.input_id)['result']['sources'], [self.input_id])
        withdrawn = self.core.withdraw_input('op-withdraw', self.input_id, 'fixture: user asked', self.rev())
        self.assertEqual(withdrawn['result']['dependents']['records'], ['obs'])

    def test_entities_and_corrections_get_the_same_refusal(self):
        message = f'is a claim ID, not a source.*such as {self.input_id}'
        with self.assertRaisesRegex(ValueError, message):
            self.core.capture_entity('op-entity', 'Fictional pantry', [self.claim_id], self.rev())
        self.observe('obs', self.input_id)
        with self.assertRaisesRegex(ValueError, message):
            self.core.correct_record('op-correct', 'obs', 'fixture: cite the claim', self.rev(), sources=[self.claim_id])

    def test_claim_on_a_withdrawn_input_is_refused_without_naming_it(self):
        self.core.withdraw_input('op-withdraw', self.input_id, 'fixture: user asked', self.rev())
        with self.assertRaisesRegex(ValueError, 'is a claim ID, not a source.*query_domain') as caught:
            self.observe('obs', self.claim_id)
        self.assertNotIn(self.input_id, str(caught.exception))

    def test_unknown_claim_id_points_to_query_domain(self):
        with self.assertRaisesRegex(ValueError, 'is a claim ID, not a source.*query_domain'):
            self.observe('obs', 'cl-' + '0' * 24)


if __name__ == '__main__':
    unittest.main()
