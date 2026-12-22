"""Additive contract changes, in force at once as provisional and reviewed by the owner afterwards.
Fictional sources only."""
import unittest
from unittest.mock import patch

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
SHELF = {'value_type': 'object', 'cardinality': 'one', 'temporal': False,
         'fields': {'room': 'string', 'mark': 'string'}, 'required': ['mark']}
ROUTE = 'nominate_domain.*review_domain_change'


class ContractAdditionTests(unittest.TestCase):
    rev, op = (getattr(test_evolution.EvolutionTests, name) for name in ('rev', 'op'))

    def setUp(self):
        test_evolution.EvolutionTests.setUp(self)
        self.agent = Evolution(self.root, writable=True)  # an ordinary save connection, without review tools
        self.e.bootstrap_domain(self.op(), 'library', LOAN, 'Reviewed fictional contract', self.rev())
        self.claim = self.agent.capture_claim(self.op(), 'library', 'Tidal Atlas', 'loan', VALUE, [self.source],
                                              self.rev())['result']['claim_id']
        self.why = self.note('Library desk: loans should link the saved notice and keep a shelf mark.')

    def note(self, words):
        self.n += 1
        saved = self.core.capture_input(operation_id=f'note-{self.n}', title='Fictional note', input_type='observation',
            content=words, author='Library desk', captured='2026-12-04', coverage='full', tags=['fixture'],
            expected_revision=self.core.discover()['revision'])
        return {'source_id': saved['result']['source_id'], 'revision': saved['revision'], 'locator': 'line 1'}

    def add(self, fields=None, existing=('stage', 'title'), engine=None, operation_id=None, sources=None, **kwargs):
        if 'new_predicate' not in kwargs:
            kwargs['fields'] = fields or {'notice': LINK}
        return (engine or self.agent).add_to_contract(
            operation_id or self.op(), 'library', kwargs.pop('predicate', 'loan'), 'Loans should link the saved notice',
            sources or [self.why], list(existing), self.rev(), **kwargs)['result']

    def add_shelf(self, **kwargs):
        return self.add(predicate='shelf', new_predicate=SHELF, existing=['copies', 'loan'], **kwargs)

    def review(self, decisions, engine=None, **approval):
        approval = approval or owner_word(self.core, 'Fixture agent: Keep the new loan fields? Fictional owner: Yes.')
        return (engine or self.agent).review_contract_additions(self.op(), decisions, 'The owner looked at them',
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

    def matched(self, claim=None):
        return (claim or self.claim) in [c['claim_id'] for c in self.agent.query_domain('library')['matches']]

    def notice(self):
        return {'source_id': self.source['source_id'], 'revision': self.source['revision'], 'locator': 'line 1'}

    def test_no_model_gap_and_update_refusal_point_to_add_to_contract(self):
        result = self.agent.nominate_domain(self.op(), 'library', 'Check the contract', self.rev())['result']
        self.assertEqual(result['status'], 'no_model_gap')
        self.assertIn('add_to_contract', result['next_step'])
        with self.assertRaisesRegex(ValueError, r"does not fit the library contract: it does not declare notice on 'loan'.*add_to_contract"):
            self.update({'notice': self.notice()})
        with self.assertRaisesRegex(ValueError, 'does not fit the library contract'):
            self.update({'stage': 3})  # a wrong type on a declared field keeps the ordinary refusal

    def test_added_field_is_usable_in_the_next_call_and_marked_provisional(self):
        before = self.read()
        added = self.add()
        self.assertEqual((added['status'], [a['field'] for a in added['added']]), ('provisional', ['notice']))
        addition_id = added['added'][0]['addition_id']
        contract = self.contract()
        self.assertEqual(contract['version'], 1)  # no reviewed version yet
        self.assertEqual(contract['contract']['predicates']['loan']['fields']['notice'], LINK)
        self.assertEqual(contract['contract']['predicates']['loan']['required'], ['title', 'stage'])
        shown = contract['provisional_fields']['loan']['notice']
        self.assertEqual((shown['addition_id'], shown['status'], shown['sources']), (addition_id, 'provisional', [self.why]))
        # discover_evolution lists it the same way, for later review.
        listed = self.agent.discover_evolution('library')['contracts']['library']
        self.assertEqual(listed['provisional_fields']['loan']['notice']['addition_id'], addition_id)
        # A nested field marks the workspace so older runtimes refuse a contract they can't check.
        self.assertEqual(self.e.store.read()[1]['evolution_format'], 5)
        # The claim saved before is unaffected: same value, approval and match, and not marked.
        after = self.read()
        self.assertEqual({k: after[k] for k in ('value', 'approval', 'authority')},
                         {k: before[k] for k in ('value', 'approval', 'authority')})
        self.assertNotIn('provisional_fields', after)
        self.assertTrue(self.matched())
        # update_claim takes it now, with the normal evidence rules, and history shows it.
        result = self.update({'notice': self.notice()})
        self.assertEqual((result['version'], result['changed_fields'], result['approval']), (2, ['notice'], 'none'))
        current = self.read()
        self.assertEqual(current['value'], {**VALUE, 'notice': self.notice()})
        self.assertEqual(current['provisional_fields'], ['notice'])
        self.assertTrue(self.matched())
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

    def test_a_new_predicate_is_usable_at_once_and_marked_provisional(self):
        early = self.agent.capture_claim(self.op(), 'library', 'Tidal Atlas', 'shelf', {'mark': 'B2'}, [self.source],
                                         self.rev())['result']['claim_id']
        self.assertEqual(self.read(early)['reason'], 'undeclared_predicate')
        added = self.add_shelf()
        self.assertEqual(added['added'][0]['kind'], 'predicate')
        contract = self.contract()
        self.assertEqual(contract['contract']['predicates']['shelf'], SHELF)
        self.assertEqual(contract['provisional_predicates']['shelf']['addition_id'], added['added'][0]['addition_id'])
        # A claim saved before the addition now matches, and one saved after does too; both are marked.
        self.assertTrue(self.matched(early))
        self.assertTrue(self.read(early)['provisional_predicate'])
        later = self.agent.capture_claim(self.op(), 'library', 'Quiet Harbor', 'shelf', {'mark': 'C1', 'room': 'East'},
                                         [self.source], self.rev())['result']['claim_id']
        self.assertTrue(self.matched(later))
        self.assertEqual(self.update({'room': 'West'}, claim=later)['changed_fields'], ['room'])
        self.assertNotIn('provisional_predicate', self.read())  # claims of reviewed predicates stay unmarked
        # A field can be added to the provisional predicate, restating its fields.
        self.add({'note': NOTE}, existing=['mark', 'room'], predicate='shelf')
        self.assertIn('note', self.contract()['provisional_fields']['shelf'])

    def test_fields_on_a_provisional_predicate_follow_its_review(self):
        shelf = self.add_shelf()['added'][0]['addition_id']
        note = self.add({'note': NOTE}, existing=['mark', 'room'], predicate='shelf')['added'][0]['addition_id']
        with self.assertRaisesRegex(ValueError, 'itself provisional'):
            self.review([{'addition_id': note, 'decision': 'confirm'}])
        result = self.review([{'addition_id': shelf, 'decision': 'roll_back'}])
        self.assertEqual(sorted((a['kind'], a['status']) for a in result['additions']),
                         [('field', 'rolled_back'), ('predicate', 'rolled_back')])
        states = self.e.store.read()[1]['contract_additions']
        self.assertEqual({row['status'] for row in states.values()}, {'rolled_back'})

    def test_a_retry_with_the_same_operation_id_is_idempotent(self):
        first = self.add(operation_id='op-addition-retry')
        again = self.add(operation_id='op-addition-retry')
        self.assertEqual(again, first)
        self.assertEqual(len(self.e.store.read()[1]['contract_additions']), 1)
        with self.assertRaises(Exception):  # the same operation ID with other arguments is not a retry
            self.add({'desk_note': NOTE}, operation_id='op-addition-retry')
        addition = first['added'][0]['addition_id']
        approval = owner_word(self.core)
        decided = self.agent.review_contract_additions('op-review-retry', [{'addition_id': addition, 'decision': 'confirm'}],
                                                       'Owner said yes', approval['approved_by'],
                                                       approval['approval_sources'], self.rev())['result']
        repeated = self.agent.review_contract_additions('op-review-retry', [{'addition_id': addition, 'decision': 'confirm'}],
                                                        'Owner said yes', approval['approved_by'],
                                                        approval['approval_sources'], self.rev())['result']
        self.assertEqual(repeated, decided)
        self.assertEqual(self.contract()['version'], 2)

    def test_a_provisional_field_does_not_loosen_an_approved_claim(self):
        word = owner_word(self.core, 'Fixture agent: Is it ready? Fictional owner: Yes.')
        self.update({'stage': 'ready'}, approval='explicit', **word)
        self.add({'desk_note': NOTE})
        self.assertEqual(self.read()['approval'], 'explicit')
        with self.assertRaisesRegex(PermissionError, 'changes only with their word'):
            self.update({'desk_note': 'hold'})
        again = owner_word(self.core, 'Fixture agent: Note "hold"? Fictional owner: Yes.', word['approved_by'])
        self.assertEqual(self.update({'desk_note': 'hold'}, approval='explicit', **again)['approval'], 'explicit')
        # The owner approved the value, not the field: the claim waits for the field's review before it matches.
        self.assertEqual((self.read()['reason'], self.matched()), ('awaiting_contract_review', False))

    def test_the_agent_must_check_what_exists_and_near_duplicates(self):
        with self.assertRaisesRegex(ValueError, r"declares these fields now.*stage, title.*existing"):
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
        # The same for predicates.
        with self.assertRaisesRegex(ValueError, r'declares these predicates now.*copies, loan'):
            self.add(predicate='shelf', new_predicate=SHELF, existing=['loan'])
        with self.assertRaisesRegex(ValueError, r"'loans' looks like loan"):
            self.add(predicate='loans', new_predicate=SHELF, existing=['copies', 'loan'])
        self.add_shelf()
        with self.assertRaisesRegex(ValueError, r'copies, loan, shelf\*'):
            self.add(predicate='hold', new_predicate=SHELF, existing=['copies', 'loan'])

    def test_the_addition_cites_an_available_source(self):
        with self.assertRaisesRegex(ValueError, 'source binding'):
            self.add(sources=[{'source_id': self.why['source_id']}])
        gone = self.note('Library desk: a note that will be withdrawn.')
        self.core.withdraw_input(self.op(), gone['source_id'], 'Fictional withdrawal', self.core.discover()['revision'])
        with self.assertRaisesRegex(ValueError, 'Cite an available source'):
            self.add(sources=[gone])

    def test_withdrawing_the_cited_source_takes_the_addition_out_of_force_and_keeps_values(self):
        addition = self.add({'desk_note': NOTE})['added'][0]['addition_id']
        self.update({'desk_note': 'hold'})
        self.core.withdraw_input(self.op(), self.why['source_id'], 'Fictional withdrawal', self.core.discover()['revision'])
        self.assertNotIn('provisional_fields', self.contract())
        current = self.read()
        self.assertEqual((current['reason'], current['value']['desk_note']), ('object_fields', 'hold'))
        # Out of force, it can't be confirmed into a reviewed version.
        with self.assertRaisesRegex(ValueError, 'out of force.*cannot be confirmed.*add_to_contract again'):
            self.review([{'addition_id': addition, 'decision': 'confirm'}])
        self.assertEqual(self.contract()['version'], 1)
        # Adding it again with an available source replaces it: one provisional row per name, and the new one is reviewable.
        again = self.add({'desk_note': NOTE}, existing=['stage', 'title'],
                         sources=[self.note('Library desk: still want the desk note.')])['added'][0]['addition_id']
        rows = self.agent.store.read()[1]['contract_additions']
        self.assertEqual((rows[addition]['status'], rows[addition]['superseded_by'], rows[again]['status']),
                         ('superseded', again, 'provisional'))
        self.assertEqual(self.read()['provisional_fields'], ['desk_note'])
        with self.assertRaisesRegex(ValueError, 'already superseded'):
            self.review([{'addition_id': addition, 'decision': 'confirm'}])
        self.review([{'addition_id': again, 'decision': 'confirm'}])
        self.assertEqual(self.contract()['version'], 2)

    def test_rolling_back_an_out_of_force_addition_retires_the_name(self):
        addition = self.add({'desk_note': NOTE})['added'][0]['addition_id']
        self.core.withdraw_input(self.op(), self.why['source_id'], 'Fictional withdrawal', self.core.discover()['revision'])
        self.review([{'addition_id': addition, 'decision': 'roll_back'}])
        with self.assertRaisesRegex(ValueError, 'was rolled back'):
            self.add({'desk_note': NOTE}, sources=[self.note('Library desk: once more.')])

    def test_changes_that_are_not_additive_are_refused_and_name_the_approved_route(self):
        many = {name: 'string' for name in ('alpha', 'bravo', 'charlie', 'delta', 'echo', 'foxtrot', 'golf', 'hotel',
                                            'india')}
        refusals = {
            f"already declares 'stage'.*{ROUTE}": ({'fields': {'stage': 'number'}}, 'loan'),  # retype
            f"single number value.*{ROUTE}": ({'fields': {'notice': 'string'}}, 'copies'),  # to an object
            f"already declares 'loan'.*{ROUTE}": ({'new_predicate': SHELF}, 'loan'),  # redefine, require
            f"not both.*{ROUTE}": ({'fields': {'notice': 'string'}, 'new_predicate': SHELF}, 'loan'),
            "no predicate 'hold'.*new_predicate": ({'fields': {'notice': 'string'}}, 'hold'),
            'Field types allow': ({'fields': {'notice': {'type': 'string', 'required': True}}}, 'loan'),
            'fields maps each': ({'fields': {}}, 'loan'),
            'at most 8 fields': ({'fields': many}, 'loan'),
            'new_predicate is a predicate': ({'new_predicate': {'value_type': 'object'}}, 'hold'),
        }
        for message, (arguments, predicate) in refusals.items():
            with self.subTest(message), self.assertRaisesRegex(ValueError, message):
                self.agent.add_to_contract(self.op(), 'library', predicate, 'Fictional', [self.why],
                                           ['copies', 'loan'] if 'new_predicate' in arguments else ['stage', 'title'],
                                           self.rev(), **arguments)
        with self.assertRaisesRegex(ValueError, 'no contract in force'):
            self.agent.add_to_contract(self.op(), 'archive', 'loan', 'Fictional', [self.why], [], self.rev(),
                                       fields={'notice': 'string'})
        self.assertNotIn('provisional_fields', self.contract())
        self.assertEqual(self.contract()['contract'], LOAN)

    def test_which_connections_may_add_and_review(self):
        with self.assertRaisesRegex(PermissionError, 'Workers'):
            self.add(engine=self.w)
        with self.assertRaisesRegex(PermissionError, 'Read-only'):
            self.add(engine=Evolution(self.root))
        unattended = Evolution(self.root, writable=True, unattended=True)
        added = self.add(engine=unattended)['added'][0]  # like capture_claim: allowed, provisional
        self.assertTrue(self.e.store.read()[1]['contract_additions'][added['addition_id']]['unattended'])
        approval = owner_word(self.core)
        decision = [{'addition_id': added['addition_id'], 'decision': 'confirm'}]
        for engine, message in ((unattended, 'needs the user present'), (self.w, 'Workers'),
                                (Evolution(self.root), 'Read-only')):
            with self.subTest(message), self.assertRaisesRegex(PermissionError, message):
                self.review(decision, engine=engine, **approval)
        # An ordinary attended save connection is enough: no operator profile.
        self.assertEqual(self.review(decision, **approval)['versions'], {'library': 2})

    def test_review_needs_the_owners_saved_words_and_is_all_or_nothing(self):
        ids = [row['addition_id'] for row in self.add({'notice': LINK, 'desk_note': NOTE})['added']]
        approval = owner_word(self.core)
        record = self.core.record_feedback(operation_id='fb', domain='library', subject='loans', text='Fine.',
                                           sources=[self.source['source_id']],
                                           expected_revision=self.core.discover()['revision'])['result']['source_id']
        not_words = [{'source_id': record, 'revision': self.core.discover()['revision'], 'locator': 'line 1'}]
        with self.assertRaises(ValueError):
            self.review([{'addition_id': ids[0], 'decision': 'confirm'}], approved_by=approval['approved_by'],
                        approval_sources=not_words)
        with self.assertRaisesRegex(ValueError, 'entity handle'):
            self.review([{'addition_id': ids[0], 'decision': 'confirm'}], approved_by='the user',
                        approval_sources=approval['approval_sources'])
        with self.assertRaisesRegex(ValueError, 'Unknown addition ID'):
            self.review([{'addition_id': ids[0], 'decision': 'confirm'},
                         {'addition_id': 'ca-missing', 'decision': 'roll_back'}], **approval)
        with self.assertRaisesRegex(ValueError, 'distinct'):
            self.review([{'addition_id': ids[0], 'decision': 'keep'}], **approval)
        contract = self.contract()
        self.assertEqual((contract['version'], sorted(contract['provisional_fields']['loan'])), (1, ['desk_note', 'notice']))

    def test_confirming_several_additions_writes_one_reviewed_version(self):
        ids = [row['addition_id'] for row in self.add({'notice': LINK, 'desk_note': NOTE})['added']]
        ids.append(self.add_shelf()['added'][0]['addition_id'])
        self.update({'notice': self.notice()})
        approval = owner_word(self.core)
        result = self.review([{'addition_id': i, 'decision': 'confirm'} for i in ids], **approval)
        self.assertEqual((result['versions'], [f['status'] for f in result['additions']]), ({'library': 2}, ['confirmed'] * 3))
        contract = self.contract()
        self.assertEqual((contract['version'], contract['authority'], contract['approval'], contract['approved_by']),
                         (2, 'owner_addition_review', 'explicit', approval['approved_by']))
        self.assertEqual(set(contract['contract']['predicates']['loan']['fields']), {'title', 'stage', 'notice', 'desk_note'})
        self.assertEqual(contract['contract']['predicates']['shelf'], SHELF)
        for key in ('provisional_fields', 'provisional_predicates'):
            self.assertNotIn(key, contract)
        self.assertNotIn('provisional_fields', self.read())
        with self.assertRaisesRegex(ValueError, 'already confirmed'):
            self.review([{'addition_id': ids[0], 'decision': 'roll_back'}])
        # Withdrawing the source the addition cited no longer matters: the reviewed version declares it.
        self.core.withdraw_input(self.op(), self.why['source_id'], 'Fictional withdrawal', self.core.discover()['revision'])
        self.assertIn('notice', self.contract()['contract']['predicates']['loan']['fields'])
        # Rolling back to the first contract drops the reviewed fields like any other version.
        self.e.rollback_domain(self.op(), 'library', 1, 'Back to the first contract', self.rev())
        self.assertEqual(self.read()['reason'], 'object_fields')

    def test_rolling_back_keeps_claims_readable_and_their_saved_values(self):
        ids = {row['field']: row['addition_id'] for row in self.add({'notice': LINK, 'desk_note': NOTE})['added']}
        shelf = self.add_shelf()['added'][0]['addition_id']
        placed = self.agent.capture_claim(self.op(), 'library', 'Tidal Atlas', 'shelf', {'mark': 'B2'}, [self.source],
                                          self.rev())['result']['claim_id']
        word = owner_word(self.core, 'Fixture agent: Link the notice? Fictional owner: Yes.')
        self.update({'notice': self.notice()}, approval='explicit', **word)
        result = self.review([{'addition_id': ids['notice'], 'decision': 'roll_back'},
                              {'addition_id': shelf, 'decision': 'roll_back'},
                              {'addition_id': ids['desk_note'], 'decision': 'confirm'}])
        rolled = {f.get('field', f['predicate']): f for f in result['additions'] if f['status'] == 'rolled_back'}
        self.assertEqual((rolled['notice']['claims_holding_a_value'], rolled['shelf']['claims_holding_a_value']), (1, 1))
        self.assertIn('rolled_back_field', rolled['notice']['note'])
        # Nothing saved changed: the value, its approval and its history are all still there.
        current = self.read()
        self.assertEqual((current['reason'], current['value']['notice'], current['approval']),
                         ('rolled_back_field', self.notice(), 'explicit'))
        self.assertEqual(len(self.agent.get_claim_history(self.claim)['versions']), 2)
        self.assertEqual((self.read(placed)['reason'], self.read(placed)['value']), ('rolled_back_predicate', {'mark': 'B2'}))
        contract = self.contract()
        self.assertEqual((contract['rolled_back_fields'], contract['rolled_back_predicates']), ({'loan': ['notice']}, ['shelf']))
        self.assertNotIn('notice', contract['contract']['predicates']['loan']['fields'])
        self.assertNotIn('shelf', contract['contract']['predicates'])
        # The claim's other fields still change; the rolled-back name can't be added again or set on a fitting claim.
        word = owner_word(self.core, 'Fixture agent: Ready? Fictional owner: Yes.', word['approved_by'])
        self.assertEqual(self.update({'stage': 'ready'}, approval='explicit', **word)['changed_fields'], ['stage'])
        with self.assertRaisesRegex(ValueError, "'notice' on 'loan' was rolled back"):
            self.add({'notice': 'string'}, ['desk_note', 'stage', 'title'])
        with self.assertRaisesRegex(ValueError, "'shelf' was rolled back"):
            self.add_shelf()
        plain = self.agent.capture_claim(self.op(), 'library', 'Salt Road', 'loan', {'title': 'Salt Road', 'stage': 'lent'},
                                         [self.source], self.rev())['result']['claim_id']
        with self.assertRaisesRegex(ValueError, "notice on 'loan' was rolled back"):
            self.update({'notice': self.notice()}, claim=plain)

    def test_withdrawing_the_owners_yes_keeps_the_confirmed_additions_in_force(self):
        approval = owner_word(self.core)
        self.review([{'addition_id': self.add()['added'][0]['addition_id'], 'decision': 'confirm'}], **approval)
        self.core.withdraw_input(self.op(), approval['approval_sources'][0]['source_id'], 'Fictional withdrawal',
                                 self.core.discover()['revision'])
        contract = self.contract()
        self.assertEqual((contract['version'], contract['approval'], contract['approval_evidence']), (2, 'explicit', 'withdrawn'))
        self.assertNotIn('approval_sources', contract)
        self.assertEqual(self.update({'notice': self.notice()})['version'], 2)

    def draft(self, contract):
        """A worker drafts and evaluates a candidate; returns its ID and the evaluation."""
        job = self.w.list_evolution_work()['eligible'][-1]  # the newest assignment
        attempt = self.w.claim_evolution_work(self.op(), job['work_id'])['result']['attempt']
        drafted = self.w.submit_evolution_result(self.op(), job['work_id'], attempt,
                                                 {'contract': contract, 'rationale': 'Fictional'})['result']
        candidate, work_id = drafted['candidate_id'], drafted['next_work_id']
        attempt = self.w.claim_evolution_work(self.op(), work_id)['result']['attempt']
        return candidate, self.w.submit_evolution_result(self.op(), work_id, attempt,
                                                         {'candidate_id': candidate})['result']['validation']

    def branch_drafting(self):
        """A provisional desk_note in use, and a claim of an undeclared predicate that starts drafting."""
        addition = self.add({'desk_note': NOTE})['added'][0]['addition_id']
        self.update({'desk_note': 'hold'})
        self.agent.capture_claim(self.op(), 'library', 'Tidal Atlas', 'branch', 'North', [self.source], self.rev())
        branch = {'value_type': 'string', 'cardinality': 'one', 'temporal': False}
        return addition, {'predicates': {**LOAN['predicates'], 'branch': branch}}

    def test_workers_draft_from_the_reviewed_contract_with_provisional_additions_listed_beside_it(self):
        self.branch_drafting()
        job = self.w.list_evolution_work()['eligible'][0]
        attempt = self.w.claim_evolution_work(self.op(), job['work_id'])['result']['attempt']
        shown = self.w.get_evolution_work(job['work_id'], attempt)['inputs']['active_contract']
        self.assertNotIn('desk_note', shown['contract']['predicates']['loan']['fields'])
        self.assertEqual(list(shown['provisional_fields']['loan']), ['desk_note'])
        self.assertIn('Leave them out of a draft', shown['provisional_note'])

    def test_a_draft_needs_no_provisional_addition_and_promotion_leaves_it_provisional(self):
        addition, drafted = self.branch_drafting()
        candidate, validation = self.draft(drafted)
        self.assertEqual((validation['passed'], validation['lost_claim_ids']), (True, []))
        # The diff is against the reviewed contract, so it shows what promotion would make reviewed.
        self.assertNotIn('desk_note', validation['contract_diff']['before']['predicates']['loan']['fields'])
        self.e.review_domain_change(self.op(), candidate, True, 'Fictional operator review', self.rev())
        contract = self.contract()
        self.assertEqual((contract['version'], contract['authority']), (2, 'operator_review'))
        self.assertNotIn('desk_note', self.agent.store.read()[1]['domains']['library']['versions']['2']['contract']
                         ['predicates']['loan']['fields'])
        self.assertEqual(contract['provisional_fields']['loan']['desk_note']['addition_id'], addition)
        self.assertEqual(self.read()['provisional_fields'], ['desk_note'])
        self.assertEqual(self.agent.store.read()[1]['contract_additions'][addition]['status'], 'provisional')
        self.review([{'addition_id': addition, 'decision': 'confirm'}])
        self.assertEqual(self.contract()['version'], 3)

    def test_a_draft_that_declares_a_provisional_addition_fails_and_cannot_be_promoted(self):
        addition, drafted = self.branch_drafting()
        drafted['predicates']['loan'] = {**LOAN['predicates']['loan'],
                                         'fields': {**LOAN['predicates']['loan']['fields'], 'desk_note': NOTE}}
        candidate, validation = self.draft(drafted)
        self.assertFalse(validation['passed'])
        self.assertEqual(validation['provisional_additions_declared'],
                         [{'addition_id': addition, 'predicate': 'loan', 'field': 'desk_note'}])
        self.assertIn('loan', validation['contract_diff']['changed_predicates'])
        with self.assertRaisesRegex(ValueError, "Only the owner's review_contract_additions"):
            self.e.review_domain_change(self.op(), candidate, True, 'Fictional operator review', self.rev())
        self.assertEqual((self.contract()['version'], self.read()['provisional_fields']), (1, ['desk_note']))

    def test_a_draft_that_declares_a_provisional_predicate_fails(self):
        addition = self.add_shelf()['added'][0]['addition_id']
        self.agent.capture_claim(self.op(), 'library', 'Tidal Atlas', 'branch', 'North', [self.source], self.rev())
        branch = {'value_type': 'string', 'cardinality': 'one', 'temporal': False}
        _, validation = self.draft({'predicates': {**LOAN['predicates'], 'shelf': SHELF, 'branch': branch}})
        self.assertEqual((validation['passed'], validation['provisional_additions_declared']),
                         (False, [{'addition_id': addition, 'predicate': 'shelf'}]))

    def test_an_owner_approved_claim_saved_before_its_field_was_added_waits_for_review(self):
        # Writes in the other order: the owner approves a claim holding a field no contract declares, then an agent
        # adds the field. The claim must not start matching with the owner's authority over an unreviewed field.
        word = owner_word(self.core, 'Fixture agent: Save it with the desk note? Fictional owner: Yes.')
        early = self.agent.capture_claim(self.op(), 'library', 'Quiet Harbor', 'loan',
                                         {**VALUE, 'title': 'Quiet Harbor', 'desk_note': 'hold'}, [self.source],
                                         self.rev(), approval='explicit', **word)['result']['claim_id']
        self.assertEqual(self.read(early)['reason'], 'object_fields')
        addition = self.add({'desk_note': NOTE})['added'][0]['addition_id']
        current = self.read(early)
        self.assertEqual((current['reason'], current['approval'], current['value']['desk_note']),
                         ('awaiting_contract_review', 'explicit', 'hold'))
        self.review([{'addition_id': addition, 'decision': 'confirm'}])
        self.assertTrue(self.matched(early))

    def test_a_standing_rule_never_writes_a_rolled_back_or_undeclared_field(self):
        rule = self.standing()
        scheduled = Evolution(self.root, writable=True, unattended=True)
        source = self.note('Your copy is ready.')
        with self.assertRaisesRegex(PermissionError, 'only the contract the owner has reviewed'):
            scheduled.capture_claim(self.op(), 'library', 'Quiet Harbor', 'loan',
                                    {**VALUE, 'title': 'Quiet Harbor', 'desk_note': 'hold'}, [source], self.rev(),
                                    approval='standing', standing_rule={'rule_id': rule, 'evidence': {'notice': source}})
        addition = self.add({'desk_note': NOTE})['added'][0]['addition_id']
        self.update({'desk_note': 'hold'})
        self.review([{'addition_id': addition, 'decision': 'roll_back'}])
        with self.assertRaisesRegex(PermissionError, 'only the contract the owner has reviewed.*desk_note'):
            self.under_rule(rule, {'desk_note': 'released'}, scheduled)

    def test_a_draft_that_migrates_a_predicate_with_a_provisional_field_fails(self):
        addition, drafted = self.branch_drafting()
        loan = drafted['predicates'].pop('loan')
        drafted['predicates']['lending'] = {**loan, 'fields': {**loan['fields'], 'desk_note': NOTE}}
        drafted['migrations'] = {'loan': {'predicate': 'lending'}}
        candidate, validation = self.draft(drafted)
        self.assertEqual((validation['passed'], validation['provisional_additions_declared']),
                         (False, [{'addition_id': addition, 'predicate': 'loan', 'field': 'desk_note'}]))
        with self.assertRaisesRegex(ValueError, 'migrates claims out of a predicate'):
            self.e.review_domain_change(self.op(), candidate, True, 'Fictional operator review', self.rev())
        self.assertEqual(self.read()['predicate'], 'loan')

    def test_a_draft_cannot_bring_back_a_rolled_back_name(self):
        addition = self.add({'desk_note': NOTE})['added'][0]['addition_id']
        self.update({'desk_note': 'hold'})
        self.review([{'addition_id': addition, 'decision': 'roll_back'}])
        self.agent.capture_claim(self.op(), 'library', 'Tidal Atlas', 'branch', 'North', [self.source], self.rev())
        branch = {'value_type': 'string', 'cardinality': 'one', 'temporal': False}
        drafted = {'predicates': {**LOAN['predicates'], 'branch': branch}}
        drafted['predicates']['loan'] = {**LOAN['predicates']['loan'],
                                         'fields': {**LOAN['predicates']['loan']['fields'], 'desk_note': NOTE}}
        _, validation = self.draft(drafted)
        self.assertEqual((validation['passed'], validation['provisional_additions_declared']),
                         (False, [{'addition_id': addition, 'predicate': 'loan', 'field': 'desk_note'}]))

    def test_a_rollback_records_whose_word_it_rests_on(self):
        approval = owner_word(self.core, 'Fixture agent: Drop the desk note? Fictional owner: Yes, drop it.')
        addition = self.add({'desk_note': NOTE})['added'][0]['addition_id']
        self.review([{'addition_id': addition, 'decision': 'roll_back'}], **approval)
        shown = self.contract()['rolled_back_additions'][addition]
        self.assertEqual((shown['field'], shown['approved_by'], shown['approval_sources']),
                         ('desk_note', approval['approved_by'], approval['approval_sources']))
        self.core.withdraw_input(self.op(), approval['approval_sources'][0]['source_id'], 'Fictional withdrawal',
                                 self.core.discover()['revision'])
        shown = self.contract()['rolled_back_additions'][addition]
        self.assertEqual(shown['approval_evidence'], 'withdrawn')
        self.assertNotIn('approved_by', shown)
        with self.assertRaisesRegex(ValueError, 'was rolled back'):
            self.add({'desk_note': NOTE}, sources=[self.note('Library desk: once more.')])

    def test_nothing_is_added_to_a_withheld_contract(self):
        _, drafted = self.branch_drafting()
        candidate, _ = self.draft(drafted)
        self.e.review_domain_change(self.op(), candidate, True, 'Fictional operator review', self.rev())
        self.core.withdraw_input(self.op(), self.source['source_id'], 'Fictional withdrawal', self.core.discover()['revision'])
        self.assertTrue(self.agent.query_domain('library', include_contract=True)['contract']['details_withheld'])
        with self.assertRaisesRegex(ValueError, 'withheld') as refused:
            self.add({'shelf_mark': 'string'}, existing=[], sources=[self.note('Library desk: shelf marks.')])
        self.assertNotIn('stage', str(refused.exception))  # the refusal names nothing of the withheld contract

    # The invariant, checked over every claim query_domain returns and over the reviewed contract itself:
    # no claim matches with authority above the agent's own (standing or explicit) while it holds a field or uses a
    # predicate that the owner-reviewed contract doesn't declare, or that an unsettled addition (provisional, in
    # force or not, or rolled back) names under the predicate the claim was saved with; and no reviewed version
    # declares an unsettled addition, under its own predicate or one a migration maps it to.
    def assert_invariant(self, order, step):
        state = self.agent.store.read()[1]
        entry = state['domains']['library']
        reviewed = entry['versions'][str(entry['active_version'])]['contract']
        unsettled = [r for r in state.get('contract_additions', {}).values() if r['status'] in ('provisional', 'rolled_back')]
        where = f'order {order}, after {step}'
        for row in unsettled:
            target = reviewed.get('migrations', {}).get(row['predicate'], {}).get('predicate')
            self.assertIsNone(target, f'{where}: a reviewed version migrates {row["predicate"]!r}, which has an unsettled addition')
            spec = reviewed['predicates'].get(row['predicate'])
            if row['kind'] == 'predicate':
                self.assertIsNone(spec, f'{where}: a reviewed version declares the unsettled predicate {row["predicate"]!r}')
            else:
                self.assertNotIn(row['field'], (spec or {}).get('fields', {}), f'{where}: a reviewed version declares {row["field"]!r}')
        for claim in self.agent.query_domain('library', limit=100)['matches']:
            if claim['approval'] not in ('standing', 'explicit'):
                continue
            spec = reviewed['predicates'].get(claim['predicate'])
            self.assertIsNotNone(spec, f'{where}: {claim["claim_id"]} matches with authority under an unreviewed predicate')
            value, saved = claim['value'], claim.get('original_predicate', claim['predicate'])
            if isinstance(value, dict):
                self.assertLessEqual(set(value), set(spec.get('fields', {})), f'{where}: {claim["claim_id"]} holds unreviewed fields')
            for row in unsettled:
                self.assertFalse(row['predicate'] == saved and (row['kind'] == 'predicate' or
                                                                (isinstance(value, dict) and row['field'] in value)),
                                 f'{where}: {claim["claim_id"]} matches with authority over the unsettled {row["addition_id"]}')

    def run_in_order(self, order):
        rule = self.standing()
        scheduled = Evolution(self.root, writable=True, unattended=True)
        self.agent.capture_claim(self.op(), 'library', 'Tidal Atlas', 'branch', 'North', [self.source], self.rev())
        added = {}

        def reviewed():
            entry = self.agent.store.read()[1]['domains']['library']
            return entry['versions'][str(entry['active_version'])]['contract']

        def under_rule(claim, value=None, changes=None):
            source = self.note('Your copy is ready.')
            cite = {'approval': 'standing', 'standing_rule': {'rule_id': rule, 'evidence': {'notice': source}}}
            if value is not None:
                return scheduled.capture_claim(self.op(), 'library', 'Quiet Harbor', 'loan', value, [source], self.rev(), **cite)
            return scheduled.update_claim(self.op(), claim, [source], 'The desk says so', self.rev(), changes=changes, **cite)

        def add():
            fields = self.contract()['contract']['predicates'].get('loan', {}).get('fields', {})
            added['source'] = self.note('Library desk: loans keep a desk note.')
            added['id'] = self.add({'desk_note': NOTE}, engine=scheduled, existing=sorted(fields),
                                   sources=[added['source']])['added'][0]['addition_id']

        def settle(decision):
            if 'id' in added:
                self.review([{'addition_id': added['id'], 'decision': decision}])

        def withdraw():
            if 'source' in added:
                self.core.withdraw_input(self.op(), added.pop('source')['source_id'], 'Fictional withdrawal',
                                         self.core.discover()['revision'])

        def draft(rename):
            # A new gap each time, so a draft runs whatever came before; nominating replaces a stale assignment.
            gap = 'room_' + 'abcdefgh'[len(added.setdefault('gaps', []))]
            added['gaps'].append(gap)
            self.agent.capture_claim(self.op(), 'library', 'Tidal Atlas', gap, 'North', [self.note('Desk: room.')], self.rev())
            self.agent.nominate_domain(self.op(), 'library', 'Fictional gap', self.rev())
            contract = reviewed()
            if 'loan' not in contract['predicates']:
                return
            predicates = {**contract['predicates'], **{name: {'value_type': 'string', 'cardinality': 'one', 'temporal': False}
                                                       for name in ['branch', *added['gaps']]}}
            loan = predicates.pop('loan') if rename else predicates['loan']
            # The draft tries to carry the addition into a reviewed version; with no addition yet it leaves the field
            # out, so a draft never makes it reviewed the legitimate way before the orders above can probe it.
            note = {'desk_note': NOTE} if 'id' in added else {}
            predicates['lending' if rename else 'loan'] = {**loan, 'fields': {**loan.get('fields', {}), **note}}
            drafted = {'predicates': predicates, **({'migrations': {'loan': {'predicate': 'lending'}}} if rename else {})}
            candidate, _ = self.draft(drafted)
            try:
                self.e.review_domain_change(self.op(), candidate, True, 'Fictional operator review', self.rev())
            except ValueError:
                self.e.review_domain_change(self.op(), candidate, False, 'Fictional operator review', self.rev())

        steps = {'C': lambda: under_rule(None, value={**VALUE, 'title': 'Quiet Harbor', 'desk_note': 'hold'}),
                 'U': lambda: under_rule(self.claim, changes={'desk_note': 'hold'}),
                 'A': add, 'R': lambda: settle('roll_back'), 'F': lambda: settle('confirm'), 'W': withdraw,
                 'D': lambda: draft(False), 'M': lambda: draft(True)}
        self.assert_invariant(order, 'setup')
        for step in order:
            try:
                steps[step]()
            except (ValueError, PermissionError):
                pass  # a refusal is an outcome too; the invariant must hold either way
            self.assert_invariant(order, step)

    def run_predicate_order(self, order):
        """Add predicate shelf (P) first, then in order: a field on it (N), withdraw the cited source of the latest
        shelf addition (W), add shelf again (E), roll back the first shelf addition (R), confirm what is provisional
        and in force (F), and save a shelf claim with the owner's approval (X). After each step the invariant holds,
        and a review changes only the additions it names and the fields made under a predicate it names."""
        scheduled = Evolution(self.root, writable=True, unattended=True)
        made = {'shelves': [], 'sources': {}}

        def shelf_fields():
            return sorted(self.contract()['contract']['predicates'].get('shelf', {}).get('fields', {}))

        def add_shelf():
            source = self.note('Library desk: books have a shelf.')
            addition = self.add(predicate='shelf', new_predicate=SHELF, existing=sorted(self.contract()['contract']['predicates']),
                                engine=scheduled, sources=[source])['added'][0]['addition_id']
            made['shelves'].append(addition); made['sources'][addition] = source

        def add_note():
            source = self.note('Library desk: shelves keep a note.')
            addition = self.add({'note': NOTE}, predicate='shelf', existing=shelf_fields(), engine=scheduled,
                                sources=[source])['added'][0]['addition_id']
            made['sources'][addition] = source

        def withdraw():
            if made['shelves'] and made['sources'].get(made['shelves'][-1]):
                source = made['sources'].pop(made['shelves'][-1])
                self.core.withdraw_input(self.op(), source['source_id'], 'Fictional withdrawal', self.core.discover()['revision'])

        def decide(decisions):
            before = {k: r['status'] for k, r in self.agent.store.read()[1].get('contract_additions', {}).items()}
            try:
                self.review(decisions)
            finally:
                after = self.agent.store.read()[1].get('contract_additions', {})
                named = {d['addition_id'] for d in decisions}
                allowed = named | {k for k, r in after.items() if r.get('on_addition') in named}
                changed = {k for k, r in after.items() if before.get(k) != r['status'] and k in before}
                self.assertLessEqual(changed, allowed, f'order {order}: a review settled additions nobody named')

        def roll_back_first():
            if made['shelves']:
                decide([{'addition_id': made['shelves'][0], 'decision': 'roll_back'}])

        def confirm():
            contract = self.contract()
            ids = [contract.get('provisional_predicates', {}).get('shelf', {}).get('addition_id'),
                   contract.get('provisional_fields', {}).get('shelf', {}).get('note', {}).get('addition_id')]
            if any(ids):
                decide([{'addition_id': i, 'decision': 'confirm'} for i in ids if i])

        def owner_claim():
            word = owner_word(self.core, 'Fixture agent: Save the shelf? Fictional owner: Yes.')
            self.agent.capture_claim(self.op(), 'library', 'Tidal Atlas', 'shelf', {'mark': 'B4', 'note': 'top'},
                                     [self.source], self.rev(), approval='explicit', **word)

        steps = {'P': add_shelf, 'N': add_note, 'W': withdraw, 'E': add_shelf, 'R': roll_back_first, 'F': confirm,
                 'X': owner_claim}
        for step in order:
            try:
                steps[step]()
            except (ValueError, PermissionError):
                pass
            self.assert_invariant(order, step)

    def test_a_replaced_predicate_takes_its_fields_and_leaves_the_new_ones_alone(self):
        first = self.add_shelf(sources=[self.note('Library desk: shelves.')])['added'][0]['addition_id']
        old_note = self.add({'note': NOTE}, predicate='shelf', existing=['mark', 'room'])['added'][0]['addition_id']
        withdrawn = self.agent.store.read()[1]['contract_additions'][first]['sources'][0]['source_id']
        self.core.withdraw_input(self.op(), withdrawn, 'Fictional withdrawal', self.core.discover()['revision'])
        second = self.add_shelf(sources=[self.note('Library desk: shelves again.')])['added'][0]['addition_id']
        rows = self.agent.store.read()[1]['contract_additions']
        self.assertEqual((rows[first]['status'], rows[old_note]['status']), ('superseded', 'superseded'))
        self.assertNotIn('note', self.contract()['contract']['predicates']['shelf'].get('fields', {}))
        new_note = self.add({'note': NOTE}, predicate='shelf', existing=['mark', 'room'])['added'][0]['addition_id']
        self.assertEqual(self.agent.store.read()[1]['contract_additions'][new_note]['on_addition'], second)
        with self.assertRaisesRegex(ValueError, 'already superseded'):
            self.review([{'addition_id': first, 'decision': 'roll_back'}])
        self.review([{'addition_id': second, 'decision': 'confirm'}, {'addition_id': new_note, 'decision': 'confirm'}])
        self.assertIn('note', self.contract()['contract']['predicates']['shelf']['fields'])

    def test_workers_are_told_what_the_owner_rolled_back(self):
        addition = self.add({'desk_note': NOTE})['added'][0]['addition_id']
        self.update({'desk_note': 'hold'})
        self.review([{'addition_id': addition, 'decision': 'roll_back'}])
        self.agent.nominate_domain(self.op(), 'library', 'Fictional gap', self.rev())
        job = self.w.list_evolution_work()['eligible'][-1]
        attempt = self.w.claim_evolution_work(self.op(), job['work_id'])['result']['attempt']
        shown = self.w.get_evolution_work(job['work_id'], attempt)['inputs']['active_contract']
        self.assertEqual(shown['rolled_back_fields'], {'loan': ['desk_note']})
        self.assertIn('rolled back by the owner', shown['rolled_back_note'])

    def standing(self, **scope):
        from test_standing_approval import EVIDENCE
        return self.agent.create_standing_rule(self.op(), 'library', ['loan'], 'The library says the loan moved on',
                                               EVIDENCE, expected_revision=self.rev(), **scope,
                                               **owner_word(self.core))['result']['rule_id']

    def under_rule(self, rule, changes, engine):
        source = self.note('Your copy is ready.')
        return engine.update_claim(self.op(), self.claim, [source], 'The desk says so', self.rev(), changes=changes,
                                   approval='standing', standing_rule={'rule_id': rule, 'evidence': {'notice': source}})

    def test_a_standing_rule_does_not_reach_a_field_added_after_the_owner_approved_it(self):
        rule = self.standing()  # every field of loan, as the owner reviewed it
        scheduled = Evolution(self.root, writable=True, unattended=True)
        addition = self.add({'desk_note': NOTE}, engine=scheduled)['added'][0]['addition_id']
        with self.assertRaisesRegex(PermissionError, 'only the contract the owner has reviewed.*desk_note.*review_contract_additions'):
            self.under_rule(rule, {'desk_note': 'hold'}, scheduled)
        # The agent may still save it as its own, and the rule still covers reviewed fields of a claim without it.
        self.update({'desk_note': 'hold'})
        self.assertEqual(self.read()['approval'], 'none')
        with self.assertRaisesRegex(PermissionError, 'desk_note'):
            self.under_rule(rule, {'stage': 'ready'}, scheduled)  # the claim would still hold it under the rule
        self.review([{'addition_id': addition, 'decision': 'confirm'}])
        self.assertEqual(self.under_rule(rule, {'stage': 'ready'}, scheduled)['result']['approval'], 'standing')

    def test_a_standing_rule_cannot_name_a_provisional_field(self):
        self.add({'desk_note': NOTE})
        with self.assertRaisesRegex(ValueError, 'declares no such field'):
            self.standing(fields=['desk_note'])

    def test_provisional_additions_cost_no_extra_core_reads(self):
        for name in ('archive', 'catalogue', 'events'):
            self.e.bootstrap_domain(self.op(), name, LOAN, 'Reviewed fictional contract', self.rev())
        def reads():
            counted = []
            real = self.agent.core_store.read
            def count():
                counted.append(1)
                return real()
            with patch.object(self.agent.core_store, 'read', count):
                found = []
                for call in (lambda: self.agent.query_domain('library'),
                             lambda: self.agent.discover_evolution(include_details=False),
                             lambda: self.agent.discover_evolution()):
                    counted.clear(); call(); found.append(len(counted))
            return found
        before = reads()
        self.add({'desk_note': NOTE})
        self.update({'desk_note': 'hold'})
        after = reads()
        self.assertEqual(after[:2], before[:2])  # query_domain shares its snapshot; the cheap listing reads none
        self.assertEqual(after[1], 0)
        self.assertLessEqual(after[2], before[2] + 1)  # one snapshot, whatever the number of domains


# Every relative order of any three of: capture under a standing rule (C), update under it (U), add the field (A),
# roll it back (R), confirm it (F), withdraw its cited source (W), draft and promote declaring it (D) and the same
# through a rename migration (M). Each order is its own test, so it runs on both stores.
ORDERS = ['CRDAMUFW', 'MRWFUACD', 'AFWMDCUR', 'UDFRCWMA', 'UWARMDCF', 'CFUDMAWR', 'DWRFAUCM', 'CMAWUFRD', 'FARDMCWU',
          'MDWUCFAR', 'UFCWDRMA']


def _in_order(order):
    def test(self):
        self.run_in_order(order)
    return test


for _order in ORDERS:
    setattr(ContractAdditionTests, f'test_the_invariant_holds_in_order_{_order}', _in_order(_order))

# Predicate shelf first (P), then every relative order of any three of: a field on it (N), withdraw its cited
# source (W), add it again (E), roll back the first one (R), confirm (F), an owner-approved shelf claim (X).
PREDICATE_ORDERS = ['PNFXERW', 'PXWFRNE', 'PREFWNX', 'PWEXNRF', 'PERXNWF', 'PFNWREX', 'PRWFXEN', 'PNXEFWR']


def _predicate_order(order):
    def test(self):
        self.run_predicate_order(order)
    return test


for _order in PREDICATE_ORDERS:
    setattr(ContractAdditionTests, f'test_the_invariant_holds_for_a_predicate_in_order_{_order}', _predicate_order(_order))


if __name__ == '__main__':
    unittest.main()
