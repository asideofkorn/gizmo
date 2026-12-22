"""Adding an optional field to a predicate of a domain contract through the reviewed path. Fictional sources only."""
import unittest

import test_evolution
from test_evolution import owner_word
from evolution import Evolution

LOAN = {'predicates': {
    'loan': {'value_type': 'object', 'cardinality': 'one', 'temporal': False,
             'fields': {'title': 'string', 'stage': 'string'}, 'required': ['title', 'stage']},
    'copies': {'value_type': 'number', 'cardinality': 'one', 'temporal': False}}}
VALUE = {'title': 'Tidal Atlas', 'stage': 'requested'}
LINK = {'type': 'object', 'fields': {'source_id': 'string', 'revision': 'string', 'locator': 'string'},
        'required': ['source_id', 'revision', 'locator']}
NOTE = {'type': 'string', 'nullable': True}


class ContractFieldTests(unittest.TestCase):
    rev, op = (getattr(test_evolution.EvolutionTests, name) for name in ('rev', 'op'))

    def setUp(self):
        test_evolution.EvolutionTests.setUp(self)
        self.agent = Evolution(self.root, writable=True)  # an ordinary save connection, without review tools
        self.e.bootstrap_domain(self.op(), 'library', LOAN, 'Reviewed fictional contract', self.rev())
        self.claim = self.agent.capture_claim(self.op(), 'library', 'Tidal Atlas', 'loan', VALUE, [self.source],
                                              self.rev())['result']['claim_id']

    def note(self, words):
        self.n += 1
        saved = self.core.capture_input(operation_id=f'note-{self.n}', title='Fictional note', input_type='observation',
            content=words, author='Library desk', captured='2026-12-04', coverage='full', tags=['fixture'],
            expected_revision=self.core.discover()['revision'])
        return {'source_id': saved['result']['source_id'], 'revision': saved['revision'], 'locator': 'line 1'}

    def propose(self, add_fields=None, engine=None):
        return (engine or self.agent).nominate_domain(self.op(), 'library', 'Loans should link the saved notice',
                                                      self.rev(), add_fields=add_fields or {'loan': {'notice': LINK}})['result']

    def approve(self, candidate, engine=None, **approval):
        approval = approval or owner_word(self.core, 'Fixture agent: Add a notice link to loans? Fictional owner: Yes.')
        return (engine or self.e).review_domain_change(self.op(), candidate, True, 'The owner said yes', self.rev(),
                                                       **approval)['result']

    def update(self, changes, **kwargs):
        return self.agent.update_claim(self.op(), self.claim, [self.note('The notice is saved.')], 'Link the notice',
                                       self.rev(), changes=changes, **kwargs)['result']

    def contract(self):
        return self.agent.query_domain('library', include_contract=True)['contract']

    def notice(self):
        return {'source_id': self.source['source_id'], 'revision': self.source['revision'], 'locator': 'line 1'}

    def test_no_model_gap_and_update_refusal_point_to_add_fields(self):
        result = self.agent.nominate_domain(self.op(), 'library', 'Check the contract', self.rev())['result']
        self.assertEqual(result['status'], 'no_model_gap')
        self.assertIn('add_fields', result['next_step'])
        with self.assertRaisesRegex(ValueError, r"does not declare notice on 'loan'.*nominate_domain.*add_fields"):
            self.update({'notice': self.notice()})
        # A wrong type on a declared field keeps the ordinary refusal.
        with self.assertRaisesRegex(ValueError, 'does not fit the library contract'):
            self.update({'stage': 3})

    def test_proposal_waits_for_the_owner_then_update_claim_accepts_the_field(self):
        candidate = self.propose()
        self.assertEqual((candidate['status'], candidate['change'], candidate['drafted_by']),
                         ('awaiting_review', 'add_optional_fields', 'core'))
        self.assertTrue(candidate['validation']['passed'])
        self.assertEqual(candidate['validation']['preserved_claim_ids'], [self.claim])
        self.assertEqual(candidate['validation']['contract_diff']['changed_predicates'], ['loan'])
        self.assertEqual(candidate['contract']['predicates']['loan']['required'], ['title', 'stage'])
        self.assertIn('review_domain_change', candidate['next_step'])
        # The same proposal again is the same candidate, and nothing is in force yet.
        self.assertEqual(self.propose()['candidate_id'], candidate['candidate_id'])
        self.assertEqual(self.contract()['version'], 1)
        self.assertIn(candidate['candidate_id'],
                      [c['candidate_id'] for c in self.agent.discover_evolution('library')['candidates']])
        with self.assertRaisesRegex(ValueError, candidate['candidate_id'] + ".*awaits the owner's review"):
            self.update({'notice': self.notice()})
        # A nested field marks the workspace so older runtimes refuse a contract they can't check.
        self.assertEqual(self.e.store.read()[1]['evolution_format'], 5)

        # Claims saved meanwhile don't make the proposal stale: it rests on the contract in force.
        self.agent.capture_claim(self.op(), 'library', 'Quiet Harbor', 'loan', {'title': 'Quiet Harbor', 'stage': 'lent'},
                                 [self.source], self.rev())
        approval = owner_word(self.core, 'Fixture agent: Add a notice link to loans? Fictional owner: Yes.')
        promoted = self.approve(candidate['candidate_id'], **approval)
        self.assertEqual((promoted['version'], promoted['approval'], promoted['approved_by']),
                         (2, 'explicit', approval['approved_by']))
        contract = self.contract()
        self.assertEqual(contract['contract']['predicates']['loan']['fields']['notice'], LINK)
        self.assertEqual((contract['approval'], contract['approved_by'], contract['approval_sources'], contract['added_fields']),
                         ('explicit', approval['approved_by'], approval['approval_sources'], {'loan': {'notice': LINK}}))

        # update_claim now takes the field, with the normal evidence and approval rules, and history shows it.
        result = self.update({'notice': self.notice()})
        self.assertEqual((result['version'], result['changed_fields'], result['approval']), (2, ['notice'], 'none'))
        view = self.agent.query_domain('library', subject='Tidal Atlas')
        current = next(c for c in view['matches'] if c['claim_id'] == self.claim)
        self.assertEqual(current['value'], {**VALUE, 'notice': self.notice()})
        self.assertEqual(current['field_updates']['notice']['version'], 2)
        history = self.agent.get_claim_history(self.claim)
        self.assertEqual([v['value'] for v in history['versions']], [VALUE, {**VALUE, 'notice': self.notice()}])
        self.assertEqual(history['fields']['notice']['version'], 2)
        # A claim without the field still fits; the user's word sets it at explicit.
        word = owner_word(self.core, 'Fixture agent: Is the note "hold"? Fictional owner: Yes.', approval['approved_by'])
        noted = self.agent.nominate_domain(self.op(), 'library', 'Loans keep a desk note', self.rev(),
                                           add_fields={'loan': {'desk_note': NOTE}})['result']
        self.approve(noted['candidate_id'])
        self.assertEqual(self.update({'desk_note': 'hold'}, approval='explicit', **word)['approval'], 'explicit')

    def test_only_additive_optional_fields_can_be_proposed(self):
        refusals = {
            "no predicate 'hold'": {'hold': {'notice': 'string'}},
            "single number value": {'copies': {'notice': 'string'}},
            'already declares stage': {'loan': {'stage': 'number'}},
            'Field types allow': {'loan': {'notice': {'type': 'string', 'required': True}}},
            'add_fields maps': {'loan': {}},
            'at most 8 fields': {'loan': {f'f{i}': 'string' for i in range(9)}},
        }
        for message, add_fields in refusals.items():
            with self.subTest(message), self.assertRaisesRegex(ValueError, message):
                self.propose(add_fields)
        with self.assertRaisesRegex(ValueError, 'no contract in force'):
            self.agent.nominate_domain(self.op(), 'archive', 'Add a field', self.rev(),
                                       add_fields={'loan': {'notice': 'string'}})
        self.assertEqual(self.agent.discover_evolution('library')['candidates'], [])

    def test_connections_that_cannot_propose_or_put_it_in_force(self):
        with self.assertRaisesRegex(PermissionError, 'Workers'):
            self.propose(engine=self.w)
        candidate = self.propose()['candidate_id']
        approval = owner_word(self.core)
        unattended_operator = Evolution(self.root, writable=True, can_execute=True, unattended=True)
        for engine, message in ((self.agent, 'operator review profile'), (self.w, 'operator review profile'),
                                (unattended_operator, 'needs the user present')):
            with self.subTest(message), self.assertRaisesRegex(PermissionError, message):
                self.approve(candidate, engine=engine, **approval)
        self.assertEqual(self.contract()['version'], 1)

    def test_approval_needs_the_owners_saved_yes(self):
        candidate = self.propose()['candidate_id']
        with self.assertRaisesRegex(PermissionError, "needs the owner's yes"):
            self.e.review_domain_change(self.op(), candidate, True, 'Looks fine', self.rev())
        approval = owner_word(self.core)
        record = self.core.record_feedback(operation_id='fb', domain='library', subject='loans', text='Fine.',
                                           sources=[self.source['source_id']],
                                           expected_revision=self.core.discover()['revision'])['result']['source_id']
        not_words = [{'source_id': record, 'revision': self.core.discover()['revision'], 'locator': 'line 1'}]
        with self.assertRaises(ValueError):
            self.approve(candidate, approved_by=approval['approved_by'], approval_sources=not_words)
        with self.assertRaisesRegex(ValueError, 'entity handle'):
            self.approve(candidate, approved_by='the user', approval_sources=approval['approval_sources'])
        with self.assertRaisesRegex(ValueError, 'go with approve=true'):
            self.e.review_domain_change(self.op(), candidate, False, 'No', self.rev(), **approval)
        self.assertEqual(self.contract()['version'], 1)
        # Declining needs no saved yes, and the same field can't be proposed again unchanged.
        self.assertEqual(self.e.review_domain_change(self.op(), candidate, False, 'Not needed', self.rev())['result']['status'],
                         'rejected')
        with self.assertRaisesRegex(ValueError, 'owner declined this field: Not needed'):
            self.propose()

    def test_a_contract_change_meanwhile_supersedes_the_proposal(self):
        first = self.propose()['candidate_id']
        other = self.propose({'loan': {'desk_note': NOTE}})['candidate_id']
        self.approve(other)
        states = {c['candidate_id']: c['status'] for c in self.agent.discover_evolution('library')['candidates']}
        self.assertEqual((states[first], states[other]), ('superseded', 'promoted'))
        with self.assertRaisesRegex(ValueError, 'complete evaluation'):
            self.approve(first)
        # Proposed again on the new contract, it goes through; a rollback supersedes a waiting one.
        again = self.propose()['candidate_id']
        self.assertNotEqual(again, first)
        self.e.rollback_domain(self.op(), 'library', 1, 'Back to the first contract', self.rev())
        states = {c['candidate_id']: c['status'] for c in self.agent.discover_evolution('library')['candidates']}
        self.assertEqual(states[again], 'superseded')
        # Back on the first contract, the promoted field is a new proposal; the promoted candidate keeps its record.
        revived = self.propose({'loan': {'desk_note': NOTE}})['candidate_id']
        states = {c['candidate_id']: c['status'] for c in self.agent.discover_evolution('library')['candidates']}
        self.assertNotIn(revived, (first, other))
        self.assertEqual((states[other], states[revived]), ('promoted', 'awaiting_review'))
        self.assertEqual(self.approve(revived)['version'], 3)

    def test_withdrawing_the_owners_yes_keeps_the_contract_in_force(self):
        approval = owner_word(self.core)
        self.approve(self.propose()['candidate_id'], **approval)
        self.core.withdraw_input(self.op(), approval['approval_sources'][0]['source_id'], 'Fictional withdrawal',
                                 self.core.discover()['revision'])
        contract = self.contract()
        self.assertEqual((contract['version'], contract['approval'], contract['approval_evidence']), (2, 'explicit', 'withdrawn'))
        self.assertNotIn('approval_sources', contract)
        self.assertIn('notice', contract['contract']['predicates']['loan']['fields'])
        self.assertEqual(self.update({'notice': self.notice()})['version'], 2)


if __name__ == '__main__':
    unittest.main()
