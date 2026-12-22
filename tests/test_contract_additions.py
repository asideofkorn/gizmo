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
        # Out of force, it can't be confirmed into a reviewed version, only rolled back.
        with self.assertRaisesRegex(ValueError, 'out of force.*only be rolled back'):
            self.review([{'addition_id': addition, 'decision': 'confirm'}])
        self.assertEqual(self.contract()['version'], 1)
        self.review([{'addition_id': addition, 'decision': 'roll_back'}])
        self.assertEqual(self.contract()['version'], 1)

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
        job = self.w.list_evolution_work()['eligible'][0]
        attempt = self.w.claim_evolution_work(self.op(), job['work_id'])['result']['attempt']
        self.w.submit_evolution_result(self.op(), job['work_id'], attempt, {'contract': contract, 'rationale': 'Fictional'})
        candidate = self.agent.discover_evolution('library')['candidates'][-1]['candidate_id']
        job = self.w.list_evolution_work()['eligible'][0]
        attempt = self.w.claim_evolution_work(self.op(), job['work_id'])['result']['attempt']
        return candidate, self.w.submit_evolution_result(self.op(), job['work_id'], attempt,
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
        with self.assertRaisesRegex(PermissionError, 'only what the owner has reviewed.*desk_note.*review_contract_additions'):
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


if __name__ == '__main__':
    unittest.main()
