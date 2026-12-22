"""Provisional optional fields on a predicate of a domain contract, reviewed by the owner afterwards.
Fictional sources only."""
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

    def add(self, fields=None, existing=('stage', 'title'), engine=None, **kwargs):
        return (engine or self.agent).add_contract_fields(
            self.op(), 'library', kwargs.pop('predicate', 'loan'), fields or {'notice': LINK},
            'Loans should link the saved notice', list(existing), self.rev(), **kwargs)['result']

    def review(self, decisions, engine=None, **approval):
        approval = approval or owner_word(self.core, 'Fixture agent: Keep the new loan fields? Fictional owner: Yes.')
        return (engine or self.agent).review_contract_fields(self.op(), decisions, 'The owner looked at them',
                                                             approval['approved_by'], approval['approval_sources'],
                                                             self.rev())['result']

    def update(self, changes, claim=None, **kwargs):
        return self.agent.update_claim(self.op(), claim or self.claim, [self.note('The notice is saved.')],
                                       'Link the notice', self.rev(), changes=changes, **kwargs)['result']

    def contract(self):
        return self.agent.query_domain('library', include_contract=True)['contract']

    def read(self, claim=None):
        view = self.agent.query_domain('library')
        return next(c for c in view['matches'] + view['provisional'] if c['claim_id'] == (claim or self.claim))

    def notice(self):
        return {'source_id': self.source['source_id'], 'revision': self.source['revision'], 'locator': 'line 1'}

    def test_no_model_gap_and_update_refusal_point_to_add_contract_fields(self):
        result = self.agent.nominate_domain(self.op(), 'library', 'Check the contract', self.rev())['result']
        self.assertEqual(result['status'], 'no_model_gap')
        self.assertIn('add_contract_fields', result['next_step'])
        with self.assertRaisesRegex(ValueError, r"does not fit the library contract: it does not declare notice on 'loan'.*add_contract_fields"):
            self.update({'notice': self.notice()})
        with self.assertRaisesRegex(ValueError, 'does not fit the library contract'):
            self.update({'stage': 3})  # a wrong type on a declared field keeps the ordinary refusal

    def test_added_field_is_usable_at_once_and_marked_provisional(self):
        added = self.add()
        self.assertEqual((added['status'], [a['field'] for a in added['added']]), ('provisional', ['notice']))
        field_id = added['added'][0]['field_id']
        contract = self.contract()
        self.assertEqual(contract['version'], 1)  # no reviewed version yet
        self.assertEqual(contract['contract']['predicates']['loan']['fields']['notice'], LINK)
        self.assertEqual(contract['contract']['predicates']['loan']['required'], ['title', 'stage'])
        self.assertEqual(contract['provisional_fields']['loan']['notice']['field_id'], field_id)
        # A nested field marks the workspace so older runtimes refuse a contract they can't check.
        self.assertEqual(self.e.store.read()[1]['evolution_format'], 5)
        # update_claim takes it now, with the normal evidence rules, and history shows it.
        result = self.update({'notice': self.notice()})
        self.assertEqual((result['version'], result['changed_fields'], result['approval']), (2, ['notice'], 'none'))
        current = self.read()
        self.assertEqual(current['value'], {**VALUE, 'notice': self.notice()})
        self.assertEqual(current['provisional_fields'], ['notice'])
        self.assertIn(self.claim, [c['claim_id'] for c in self.agent.query_domain('library')['matches']])
        history = self.agent.get_claim_history(self.claim)
        self.assertEqual([v['value'] for v in history['versions']], [VALUE, {**VALUE, 'notice': self.notice()}])
        # capture_claim takes it too, and a claim without it still matches unmarked.
        other = self.agent.capture_claim(self.op(), 'library', 'Quiet Harbor', 'loan',
                                         {'title': 'Quiet Harbor', 'stage': 'lent', 'notice': self.notice()},
                                         [self.source], self.rev())['result']['claim_id']
        self.assertEqual(self.read(other)['provisional_fields'], ['notice'])
        plain = self.agent.capture_claim(self.op(), 'library', 'Salt Road', 'loan', {'title': 'Salt Road', 'stage': 'lent'},
                                         [self.source], self.rev())['result']['claim_id']
        self.assertNotIn('provisional_fields', self.read(plain))
        # discover tells every client that fields wait for review.
        self.assertEqual(self.core.discover()['fields_to_review']['provisional_fields'], {'library': 1})

    def test_a_provisional_field_does_not_loosen_an_approved_claim(self):
        word = owner_word(self.core, 'Fixture agent: Is it ready? Fictional owner: Yes.')
        self.update({'stage': 'ready'}, approval='explicit', **word)
        self.add({'desk_note': NOTE})
        with self.assertRaisesRegex(PermissionError, 'changes only with their word'):
            self.update({'desk_note': 'hold'})
        again = owner_word(self.core, 'Fixture agent: Note "hold"? Fictional owner: Yes.', word['approved_by'])
        self.assertEqual(self.update({'desk_note': 'hold'}, approval='explicit', **again)['approval'], 'explicit')

    def test_the_agent_must_check_existing_fields_and_near_duplicates(self):
        with self.assertRaisesRegex(ValueError, r"declares these fields now.*stage, title.*existing_fields"):
            self.add(existing=['title'])
        self.add({'desk_note': NOTE})
        with self.assertRaisesRegex(ValueError, r"desk_note\*"):
            self.add({'notice': LINK})  # the provisional field is now part of what to restate
        existing = ['desk_note', 'stage', 'title']
        with self.assertRaisesRegex(ValueError, r"already declares 'desk_note' \(provisional\)"):
            self.add({'desk_note': 'string'}, existing)
        with self.assertRaisesRegex(ValueError, r"'desk_notes' looks like desk_note.*not_same_as"):
            self.add({'desk_notes': 'string'}, existing)
        with self.assertRaisesRegex(ValueError, r"'stages' looks like stage"):
            self.add({'stages': 'string'}, existing)
        added = self.add({'stage_reason': 'string'}, existing, not_same_as=['stage'])
        self.assertEqual(added['added'][0]['field'], 'stage_reason')

    def test_only_additive_optional_fields_on_existing_object_predicates(self):
        many = {name: 'string' for name in ('alpha', 'bravo', 'charlie', 'delta', 'echo', 'foxtrot', 'golf', 'hotel',
                                            'india')}
        refusals = {
            "no predicate 'hold'": ({'notice': 'string'}, 'hold'),
            'single number value': ({'notice': 'string'}, 'copies'),
            "already declares 'stage'": ({'stage': 'number'}, 'loan'),
            'Field types allow': ({'notice': {'type': 'string', 'required': True}}, 'loan'),
            'fields maps each': ({}, 'loan'),
            'at most 8 fields': (many, 'loan'),
        }
        for message, (fields, predicate) in refusals.items():
            with self.subTest(message), self.assertRaisesRegex(ValueError, message):
                self.agent.add_contract_fields(self.op(), 'library', predicate, fields, 'Fictional', ['stage', 'title'],
                                               self.rev())
        with self.assertRaisesRegex(ValueError, 'no contract in force'):
            self.agent.add_contract_fields(self.op(), 'archive', 'loan', {'notice': 'string'}, 'Fictional', [], self.rev())
        self.assertNotIn('provisional_fields', self.contract())

    def test_which_connections_may_add_and_review(self):
        with self.assertRaisesRegex(PermissionError, 'Workers'):
            self.add(engine=self.w)
        unattended = Evolution(self.root, writable=True, unattended=True)
        field_id = self.add(engine=unattended)['added'][0]['field_id']  # like capture_claim: allowed, provisional
        approval = owner_word(self.core)
        for engine, message in ((unattended, 'needs the user present'), (self.w, 'Workers'),
                                (Evolution(self.root), 'Read-only')):
            with self.subTest(message), self.assertRaisesRegex(PermissionError, message):
                self.review([{'field_id': field_id, 'decision': 'accept'}], engine=engine, **approval)
        # An ordinary attended save connection is enough: no operator profile.
        self.assertEqual(self.review([{'field_id': field_id, 'decision': 'accept'}], **approval)['versions'], {'library': 2})

    def test_review_needs_the_owners_saved_words_and_is_all_or_nothing(self):
        ids = [row['field_id'] for row in self.add({'notice': LINK, 'desk_note': NOTE})['added']]
        approval = owner_word(self.core)
        record = self.core.record_feedback(operation_id='fb', domain='library', subject='loans', text='Fine.',
                                           sources=[self.source['source_id']],
                                           expected_revision=self.core.discover()['revision'])['result']['source_id']
        not_words = [{'source_id': record, 'revision': self.core.discover()['revision'], 'locator': 'line 1'}]
        with self.assertRaises(ValueError):
            self.review([{'field_id': ids[0], 'decision': 'accept'}], approved_by=approval['approved_by'],
                        approval_sources=not_words)
        with self.assertRaisesRegex(ValueError, 'entity handle'):
            self.review([{'field_id': ids[0], 'decision': 'accept'}], approved_by='the user',
                        approval_sources=approval['approval_sources'])
        with self.assertRaisesRegex(ValueError, 'Unknown field ID'):
            self.review([{'field_id': ids[0], 'decision': 'accept'}, {'field_id': 'cf-missing', 'decision': 'reject'}],
                        **approval)
        with self.assertRaisesRegex(ValueError, 'distinct'):
            self.review([{'field_id': ids[0], 'decision': 'keep'}], **approval)
        contract = self.contract()
        self.assertEqual((contract['version'], sorted(contract['provisional_fields']['loan'])), (1, ['desk_note', 'notice']))

    def test_accepting_several_fields_writes_one_reviewed_version(self):
        ids = [row['field_id'] for row in self.add({'notice': LINK, 'desk_note': NOTE})['added']]
        self.update({'notice': self.notice()})
        approval = owner_word(self.core)
        result = self.review([{'field_id': i, 'decision': 'accept'} for i in ids], **approval)
        self.assertEqual((result['versions'], [f['status'] for f in result['fields']]), ({'library': 2}, ['accepted'] * 2))
        contract = self.contract()
        self.assertEqual((contract['version'], contract['authority'], contract['approval'], contract['approved_by']),
                         (2, 'owner_field_review', 'explicit', approval['approved_by']))
        self.assertEqual(set(contract['contract']['predicates']['loan']['fields']), {'title', 'stage', 'notice', 'desk_note'})
        self.assertNotIn('provisional_fields', contract)
        self.assertNotIn('provisional_fields', self.read())
        self.assertNotIn('fields_to_review', self.core.discover())
        with self.assertRaisesRegex(ValueError, 'already accepted'):
            self.review([{'field_id': ids[0], 'decision': 'reject'}])
        # Rolling back to the first contract drops the reviewed fields like any other version.
        self.e.rollback_domain(self.op(), 'library', 1, 'Back to the first contract', self.rev())
        self.assertEqual(self.read()['reason'], 'object_fields')

    def test_rejecting_a_field_keeps_claims_readable_and_saved_values(self):
        ids = {row['field']: row['field_id'] for row in self.add({'notice': LINK, 'desk_note': NOTE})['added']}
        self.update({'notice': self.notice()})
        result = self.review([{'field_id': ids['notice'], 'decision': 'reject'},
                              {'field_id': ids['desk_note'], 'decision': 'accept'}])
        rejected = next(f for f in result['fields'] if f['field'] == 'notice')
        self.assertEqual((rejected['status'], rejected['claims_holding_a_value']), ('rejected', 1))
        self.assertIn('rejected_field', rejected['note'])
        current = self.read()
        self.assertEqual((current['reason'], current['value']['notice']), ('rejected_field', self.notice()))
        self.assertEqual(self.contract()['rejected_fields'], {'loan': ['notice']})
        self.assertNotIn('notice', self.contract()['contract']['predicates']['loan']['fields'])
        # The claim's other fields still change; the rejected name can't be added again or set on a fitting claim.
        self.assertEqual(self.update({'stage': 'ready'})['changed_fields'], ['stage'])
        with self.assertRaisesRegex(ValueError, "owner rejected 'notice'"):
            self.add({'notice': 'string'}, ['desk_note', 'stage', 'title'])
        plain = self.agent.capture_claim(self.op(), 'library', 'Salt Road', 'loan', {'title': 'Salt Road', 'stage': 'lent'},
                                         [self.source], self.rev())['result']['claim_id']
        with self.assertRaisesRegex(ValueError, "the owner rejected notice on 'loan'"):
            self.update({'notice': self.notice()}, claim=plain)

    def test_withdrawing_the_owners_yes_keeps_the_accepted_fields_in_force(self):
        approval = owner_word(self.core)
        self.review([{'field_id': self.add()['added'][0]['field_id'], 'decision': 'accept'}], **approval)
        self.core.withdraw_input(self.op(), approval['approval_sources'][0]['source_id'], 'Fictional withdrawal',
                                 self.core.discover()['revision'])
        contract = self.contract()
        self.assertEqual((contract['version'], contract['approval'], contract['approval_evidence']), (2, 'explicit', 'withdrawn'))
        self.assertNotIn('approval_sources', contract)
        self.assertEqual(self.update({'notice': self.notice()})['version'], 2)

    def test_a_drafted_contract_must_keep_claims_that_use_a_provisional_field(self):
        self.add({'desk_note': NOTE})
        self.update({'desk_note': 'hold'})
        self.agent.capture_claim(self.op(), 'library', 'Tidal Atlas', 'branch', 'North', [self.source], self.rev())
        job = self.w.list_evolution_work()['eligible'][0]
        attempt = self.w.claim_evolution_work(self.op(), job['work_id'])['result']['attempt']
        without = {'predicates': {**LOAN['predicates'],
                                  'branch': {'value_type': 'string', 'cardinality': 'one', 'temporal': False}}}
        self.w.submit_evolution_result(self.op(), job['work_id'], attempt, {'contract': without, 'rationale': 'Fictional'})
        candidate = self.agent.discover_evolution('library')['candidates'][-1]['candidate_id']
        job = self.w.list_evolution_work()['eligible'][0]
        attempt = self.w.claim_evolution_work(self.op(), job['work_id'])['result']['attempt']
        validation = self.w.submit_evolution_result(self.op(), job['work_id'], attempt,
                                                    {'candidate_id': candidate})['result']['validation']
        self.assertEqual((validation['passed'], validation['lost_claim_ids']), (False, [self.claim]))


if __name__ == '__main__':
    unittest.main()
