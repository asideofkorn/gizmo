"""Additive contract changes, in force at once as provisional and reviewed by the owner afterwards.
Fictional sources only."""
import unittest
from unittest.mock import patch

import test_evolution
import evolution_additions
from test_evolution import owner_word
from core import Core
from evolution import Evolution

LOAN = {'predicates': {
    'loan': {'value_type': 'object', 'cardinality': 'one', 'temporal': False,
             'fields': {'title': 'string', 'stage': 'string'}, 'required': ['title', 'stage']},
    'copies': {'value_type': 'number', 'cardinality': 'one', 'temporal': False}}}
VALUE = {'title': 'Tidal Atlas', 'stage': 'requested'}
LINK = {'type': 'object', 'fields': {'source_id': 'string', 'revision': 'string', 'locator': 'string'},
        'required': ['source_id', 'revision', 'locator']}
NOTE = {'type': 'string', 'nullable': True}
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
        kwargs['fields'] = fields or {'notice': LINK}
        return (engine or self.agent).add_to_contract(
            operation_id or self.op(), 'library', kwargs.pop('predicate', 'loan'), 'Loans should link the saved notice',
            sources or [self.why], list(existing), self.rev(), **kwargs)['result']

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
        # Readers see that it is not reviewed, and how far the words it cites may direct Gizmo.
        self.assertEqual((shown['reviewed'], shown['cited_trust']), (False, 'untrusted'))
        self.assertIn('not reviewed', contract['provisional_note'])
        self.assertIn('agent', self.e.store.read()[1]['contract_additions'][addition_id]['writer'])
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
        self.assertEqual((current['provisional_fields'], current['reason']), (['notice'], 'provisional_field'))
        self.assertFalse(self.matched())  # usable, but never in matches until the owner reviews the field
        history = self.agent.get_claim_history(self.claim)
        self.assertEqual([v['value'] for v in history['versions']], [VALUE, {**VALUE, 'notice': self.notice()}])
        # capture_claim takes it too, and a claim without it still matches unmarked.
        other = self.agent.capture_claim(self.op(), 'library', 'Quiet Harbor', 'loan',
                                         {'title': 'Quiet Harbor', 'stage': 'lent', 'notice': self.notice()},
                                         [self.source], self.rev())['result']['claim_id']
        self.assertEqual((self.read(other)['provisional_fields'], self.read(other)['reason']), (['notice'], 'provisional_field'))
        plain = self.agent.capture_claim(self.op(), 'library', 'Salt Road', 'loan', {'title': 'Salt Road', 'stage': 'lent'},
                                         [self.source], self.rev())['result']['claim_id']
        self.assertNotIn('provisional_fields', self.read(plain))
        self.assertTrue(self.matched(plain))
        # Drafting never sees the addition: a claim holding the field is a model gap, as it would be without it.
        self.assertEqual(self.agent.nominate_domain(self.op(), 'library', 'Check', self.rev())['result']['status'],
                         'nominated')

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
        # The owner's approval can't rest on a field they haven't reviewed: they confirm the field first.
        with self.assertRaisesRegex(PermissionError, "can't rest on a field they haven't reviewed.*desk_note"):
            self.update({'desk_note': 'hold'}, approval='explicit', **again)
        self.assertEqual((self.read()['approval'], self.matched()), ('explicit', True))
        addition = self.contract()['provisional_fields']['loan']['desk_note']['addition_id']
        self.review([{'addition_id': addition, 'decision': 'confirm'}])
        self.assertEqual(self.update({'desk_note': 'hold'}, approval='explicit', **again)['approval'], 'explicit')
        self.assertEqual((self.read()['value']['desk_note'], self.matched()), ('hold', True))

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
        # Out of force it keeps its label, so the claim stays where it was in its cardinality group.
        self.assertEqual((current['reason'], current['value']['desk_note']), ('provisional_field', 'hold'))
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
        with self.assertRaisesRegex(ValueError, 'was rolled back by the owner'):
            self.add({'desk_note': NOTE}, sources=[self.note('Library desk: once more.')])

    def test_changes_that_are_not_additive_are_refused_and_name_the_approved_route(self):
        many = {name: 'string' for name in ('alpha', 'bravo', 'charlie', 'delta', 'echo', 'foxtrot', 'golf', 'hotel',
                                            'india')}
        refusals = {
            f"already declares 'stage'.*{ROUTE}": ({'fields': {'stage': 'number'}}, 'loan'),  # retype
            f"single number value.*{ROUTE}": ({'fields': {'notice': 'string'}}, 'copies'),  # to an object
            f"no predicate 'hold'.*{ROUTE}": ({'fields': {'notice': 'string'}}, 'hold'),  # a new predicate
            'Field types allow': ({'fields': {'notice': {'type': 'string', 'required': True}}}, 'loan'),
            'fields maps each': ({'fields': {}}, 'loan'),
            'at most 8 fields': ({'fields': many}, 'loan'),
        }
        for message, (arguments, predicate) in refusals.items():
            with self.subTest(message), self.assertRaisesRegex(ValueError, message):
                self.agent.add_to_contract(self.op(), 'library', predicate, 'Fictional', [self.why],
                                           ['stage', 'title'], self.rev(), **arguments)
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
        self.update({'notice': self.notice()})
        approval = owner_word(self.core)
        result = self.review([{'addition_id': i, 'decision': 'confirm'} for i in ids], **approval)
        self.assertEqual((result['versions'], [f['status'] for f in result['additions']]), ({'library': 2}, ['confirmed'] * 2))
        contract = self.contract()
        self.assertEqual((contract['version'], contract['authority'], contract['approval'], contract['approved_by']),
                         (2, 'owner_addition_review', 'explicit', approval['approved_by']))
        self.assertEqual(set(contract['contract']['predicates']['loan']['fields']), {'title', 'stage', 'notice', 'desk_note'})
        self.assertNotIn('provisional_fields', contract)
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
        word = owner_word(self.core, 'Fixture agent: Link the notice? Fictional owner: Yes.')
        self.update({'notice': self.notice()})
        result = self.review([{'addition_id': ids['notice'], 'decision': 'roll_back'},
                              {'addition_id': ids['desk_note'], 'decision': 'confirm'}])
        rolled = {f['field']: f for f in result['additions'] if f['status'] == 'rolled_back'}
        self.assertEqual(rolled['notice']['claims_holding_a_value'], 1)
        self.assertIn('rolled_back_field', rolled['notice']['note'])
        # Nothing saved changed: the value, its approval and its history are all still there.
        current = self.read()
        self.assertEqual((current['reason'], current['value']['notice'], current['approval']),
                         ('rolled_back_field', self.notice(), 'none'))
        self.assertEqual(len(self.agent.get_claim_history(self.claim)['versions']), 2)
        contract = self.contract()
        self.assertEqual(contract['rolled_back_fields'], {'loan': ['notice']})
        self.assertNotIn('notice', contract['contract']['predicates']['loan']['fields'])
        # The claim's other fields still change; the rolled-back name can't be added again or set on a fitting claim.
        word = owner_word(self.core, 'Fixture agent: Ready? Fictional owner: Yes.', word['approved_by'])
        with self.assertRaisesRegex(PermissionError, "can't rest on a field they haven't reviewed.*notice"):
            self.update({'stage': 'ready'}, approval='explicit', **word)  # the owner approves it without the field
        self.assertEqual(self.update({'stage': 'ready'})['changed_fields'], ['stage'])
        with self.assertRaisesRegex(ValueError, "'notice' on 'loan' was rolled back by the owner"):
            self.add({'notice': 'string'}, ['desk_note', 'stage', 'title'])
        plain = self.agent.capture_claim(self.op(), 'library', 'Salt Road', 'loan', {'title': 'Salt Road', 'stage': 'lent'},
                                         [self.source], self.rev())['result']['claim_id']
        with self.assertRaisesRegex(ValueError, "notice on 'loan', which the owner rolled back"):
            self.update({'notice': self.notice()}, claim=plain)

    def test_an_addition_citing_a_record_a_withdrawal_reached_goes_out_of_force(self):
        # The addition cites an observation, not the input behind it: withdrawing that input reaches the observation.
        saved = self.core.capture_observation(self.op(), 'library', 'Tidal Atlas', 'The desk wants a note on loans.',
                                              [self.why['source_id']], self.core.discover()['revision'])
        observation = {'source_id': saved['result']['source_id'], 'revision': saved['revision'], 'locator': 'line 1'}
        self.add({'desk_note': NOTE}, sources=[observation])
        self.assertEqual(list(self.contract()['provisional_fields']['loan']), ['desk_note'])
        self.core.withdraw_input(self.op(), self.why['source_id'], 'Fictional withdrawal', self.core.discover()['revision'])
        self.assertNotIn('provisional_fields', self.contract())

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

    def test_workers_draft_from_the_reviewed_contract_and_never_see_provisional_additions(self):
        self.branch_drafting()
        job = self.w.list_evolution_work()['eligible'][0]
        attempt = self.w.claim_evolution_work(self.op(), job['work_id'])['result']['attempt']
        inputs = self.w.get_evolution_work(job['work_id'], attempt)['inputs']
        shown = inputs['active_contract']
        self.assertNotIn('desk_note', shown['contract']['predicates']['loan']['fields'])
        # Drafting reads owner-only: the addition is not listed, and the claim holding it is a model gap, as it would
        # be without the addition. Workers get no trust level either.
        self.assertNotIn('provisional_fields', shown)
        self.assertIn(self.claim, {gap['claim_id'] for gap in inputs['model_gaps']})
        read = self.agent.discover_evolution('library')['contracts']['library']['provisional_fields']['loan']['desk_note']
        self.assertEqual(read['cited_trust'], 'untrusted')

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

    def test_a_draft_that_declares_a_provisional_field_is_promoted_and_supersedes_it(self):
        # An agent's addition can't block the operator's reviewed route: the promoted version decides the field.
        addition, drafted = self.branch_drafting()
        drafted['predicates']['loan'] = {**LOAN['predicates']['loan'],
                                         'fields': {**LOAN['predicates']['loan']['fields'], 'desk_note': NOTE}}
        candidate, validation = self.draft(drafted)
        self.assertTrue(validation['passed'])
        self.assertNotIn('provisional_additions_declared', validation)
        result = self.e.review_domain_change(self.op(), candidate, True, 'Fictional operator review', self.rev())['result']
        self.assertEqual(result['superseded_additions'], [addition])
        row = self.agent.store.read()[1]['contract_additions'][addition]
        self.assertEqual((row['status'], row['superseded_by']), ('superseded', 'review_domain_change:2'))
        contract = self.contract()
        self.assertEqual((contract['version'], contract.get('provisional_fields')), (2, None))
        self.assertTrue(self.matched())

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
                         ('provisional_field', 'explicit', 'hold'))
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
        with self.assertRaisesRegex(ValueError, "desk_note on 'loan', which the owner rolled back"):
            self.under_rule(rule, {'desk_note': 'released'}, scheduled)

    def test_a_draft_that_migrates_a_predicate_with_a_provisional_field_supersedes_it(self):
        addition, drafted = self.branch_drafting()
        loan = drafted['predicates'].pop('loan')
        drafted['predicates']['lending'] = loan
        drafted['migrations'] = {'loan': {'predicate': 'lending'}}
        candidate, validation = self.draft(drafted)
        self.assertEqual((validation['passed'], validation.get('provisional_additions_declared')), (True, None))
        result = self.e.review_domain_change(self.op(), candidate, True, 'Fictional operator review', self.rev())['result']
        self.assertEqual(result['superseded_additions'], [addition])
        self.assertEqual(self.read()['predicate'], 'lending')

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
        with self.assertRaisesRegex(ValueError, 'was rolled back by the owner'):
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
    # no claim matches, whatever its approval, while it holds a field the owner-reviewed contract doesn't declare,
    # or a field that is unsettled (provisional, in force or not, or retired by a rollback) under the predicate the
    # claim was saved with or reads under; and no reviewed version declares a provisional field under its predicate,
    # nor migrates a predicate that has one (promotion supersedes such fields).
    def assert_invariant(self, where, step=None):
        where = f'{where}, after {step}' if step else where
        state = self.agent.store.read()[1]
        entry = state['domains']['library']
        reviewed = entry['versions'][str(entry['active_version'])]['contract']
        provisional = {(r['predicate'], r['field']) for r in state.get('contract_additions', {}).values()
                       if r['status'] == 'provisional'}
        # A rollback holds under every name a rename ever connected its predicate to, either way, in any version.
        renames = {(old, spec.get('predicate', old)) for version in entry['versions'].values()
                   for old, spec in (version['contract'].get('migrations') or {}).items()}
        renames |= {(r['from'], r['to']) for r in state.get('contract_renames', {}).values()}
        retired = set()
        for row in state.get('retired_contract_fields', {}).values():
            names, grown = {row['predicate']}, True
            while grown:
                grown = {b for a, b in renames | {(b, a) for a, b in renames} if a in names} - names
                names |= grown
            retired |= {(name, row['field']) for name in names}
        unsettled = provisional | retired
        migrations = reviewed.get('migrations', {})
        for predicate, field in provisional:
            # Only the owner's confirm makes a provisional field reviewed (it is then no longer provisional).
            target = migrations.get(predicate, {}).get('predicate')
            self.assertIsNone(target, f'{where}: a reviewed version migrates {predicate!r}, which has a provisional field')
            self.assertNotIn(field, (reviewed['predicates'].get(predicate) or {}).get('fields', {}),
                             f'{where}: a reviewed version declares the provisional {field!r} on {predicate!r}')
        for claim in self.agent.query_domain('library', limit=100)['matches']:
            spec = reviewed['predicates'].get(claim['predicate'])
            self.assertIsNotNone(spec, f'{where}: {claim["claim_id"]} matches under an unreviewed predicate')
            value, saved = claim['value'], claim.get('original_predicate', claim['predicate'])
            if isinstance(value, dict):
                self.assertLessEqual(set(value), set(spec.get('fields', {})), f'{where}: {claim["claim_id"]} holds unreviewed fields')
                self.assertFalse({(name, field) for field in value for name in (saved, claim['predicate'])} & unsettled,
                                 f'{where}: {claim["claim_id"]} matches while holding an unsettled field')

    def standing_without(self, field='desk_note'):
        """How every claim that doesn't hold field reads: matched (None) or its provisional reason. An addition, its
        rollback, its withdrawal and its supersession must leave this unchanged."""
        view = self.agent.query_domain('library', limit=100)
        return {claim['claim_id']: claim.get('reason') for claim in view['matches'] + view['provisional']
                if not (isinstance(claim['value'], dict) and field in claim['value'])}

    def assert_exit(self, where):
        """Liveness: from here the operator can always reach a readable contract with no field waiting for the owner,
        by making the bootstrapped version (which has no candidate, so it is never withheld) the one in force."""
        self.e.rollback_domain(self.op(), 'library', 1, 'Fictional operator exit', self.rev())  # even if already in force
        state = self.stored()
        self.assertEqual([r['addition_id'] for r in state.get('contract_additions', {}).values()
                          if r['status'] == 'provisional'], [], f'{where}: a field still waits after the exit')
        self.assertFalse(self.agent.query_domain('library', include_contract=True)['contract'].get('details_withheld'),
                         f'{where}: the contract is still withheld after the exit')
        self.assert_invariant(where, 'the exit')

    def run_in_order(self, order):
        rule = self.standing()
        scheduled = Evolution(self.root, writable=True, unattended=True)
        self.agent.capture_claim(self.op(), 'library', 'Tidal Atlas', 'branch', 'North', [self.source], self.rev())
        # An owner-approved claim that holds the field from the start, so every order puts the owner's authority at stake.
        word = owner_word(self.core, 'Fixture agent: Save Owned Book with its desk note? Fictional owner: Yes.')
        self.agent.capture_claim(self.op(), 'library', 'Owned Book', 'loan',
                                 {'title': 'Owned Book', 'stage': 'lent', 'desk_note': 'kept'}, [self.source], self.rev(),
                                 approval='explicit', **word)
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

        def draft(rename, carry=True):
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
            note = {'desk_note': NOTE} if 'id' in added and carry else {}
            predicates['lending' if rename else 'loan'] = {**loan, 'fields': {**loan.get('fields', {}), **note}}
            drafted = {'predicates': predicates, **({'migrations': {'loan': {'predicate': 'lending'}}} if rename else {})}
            candidate, _ = self.draft(drafted)
            try:
                self.e.review_domain_change(self.op(), candidate, True, 'Fictional operator review', self.rev())
            except ValueError:
                self.e.review_domain_change(self.op(), candidate, False, 'Fictional operator review', self.rev())

        def back_to(version):
            # An operator moves the version in force: to the first one (K), or to the newest one (J).
            entry = self.agent.store.read()[1]['domains']['library']
            version = version or max(int(v) for v in entry['versions'])
            if version != entry['active_version']:
                self.e.rollback_domain(self.op(), 'library', version, 'Fictional operator rollback', self.rev())

        steps = {'C': lambda: under_rule(None, value={**VALUE, 'title': 'Quiet Harbor', 'desk_note': 'hold'}),
                 'U': lambda: under_rule(self.claim, changes={'desk_note': 'hold'}),
                 'A': add, 'R': lambda: settle('roll_back'), 'F': lambda: settle('confirm'), 'W': withdraw,
                 'D': lambda: draft(False), 'M': lambda: draft(True), 'N': lambda: draft(True, carry=False),
                 'K': lambda: back_to(1), 'J': lambda: back_to(None)}
        self.assert_invariant(order, 'setup')
        for step in order:
            before = self.standing_without() if step in 'ARW' else None
            try:
                steps[step]()
            except (ValueError, PermissionError):
                pass  # a refusal is an outcome too; the invariant must hold either way
            self.assert_invariant(order, step)
            if before is not None:  # adding, rolling back and withdrawing move no claim without the field
                self.assertEqual(self.standing_without(), before, f'{order}, after {step}: a claim without the field moved')
        self.assert_exit(order)

    def test_workers_are_told_what_the_owner_rolled_back(self):
        addition = self.add({'desk_note': NOTE})['added'][0]['addition_id']
        self.update({'desk_note': 'hold'})
        self.review([{'addition_id': addition, 'decision': 'roll_back'}])
        # A claim holding a rolled-back field is no model gap; a new predicate is.
        self.assertEqual(self.agent.nominate_domain(self.op(), 'library', 'Check', self.rev())['result']['status'],
                         'no_model_gap')
        self.agent.capture_claim(self.op(), 'library', 'Tidal Atlas', 'branch', 'North', [self.source], self.rev())
        job = self.w.list_evolution_work()['eligible'][-1]
        attempt = self.w.claim_evolution_work(self.op(), job['work_id'])['result']['attempt']
        shown = self.w.get_evolution_work(job['work_id'], attempt)['inputs']['active_contract']
        self.assertEqual(shown['rolled_back_fields'], {'loan': ['desk_note']})
        self.assertIn('rolled back by the owner', shown['provisional_note'])

    # ---- The state table: every addition state against every operation, with the contract visible or withheld.
    # A cell builds its own workspace: an operator-promoted contract (so it can be withheld), a standing rule for loan
    # with no field limit, then the addition in its state with its cited source live, withdrawn or purged, and claims
    # that hold the field. Then the operation runs and the cell's expected outcome is asserted, and the invariant.

    def build_cell(self, addition, source, visible):
        cell = {'rule': self.standing(), 'addition': None}
        cell['base'] = self.note('Library desk: books sit in branches.')
        self.agent.capture_claim(self.op(), 'library', 'Tidal Atlas', 'branch', 'North', [cell['base']], self.rev())
        branch = {'value_type': 'string', 'cardinality': 'one', 'temporal': False}
        candidate, _ = self.draft({'predicates': {**LOAN['predicates'], 'branch': branch}})
        self.e.review_domain_change(self.op(), candidate, True, 'Fictional operator review', self.rev())
        cell['candidate'] = candidate
        if addition != 'never':
            cell['source'] = self.note('Library desk: loans keep a desk note.')
            cell['addition'] = self.add({'desk_note': NOTE}, sources=[cell['source']])['added'][0]['addition_id']
            self.update({'desk_note': 'hold'})
            if addition != 'provisional':
                self.review([{'addition_id': cell['addition'], 'decision': 'confirm' if addition == 'confirmed' else 'roll_back'}])
            if source != 'live':
                self.withdraw(cell['source'])
            if source == 'purged':
                self.core.store.purge_withdrawn()
        if not visible:
            self.withdraw(cell['base'])
            self.assertTrue(self.agent.query_domain('library', include_contract=True)['contract']['details_withheld'])
        return cell

    def withdraw(self, source):
        self.core.withdraw_input(self.op(), source['source_id'], 'Fictional withdrawal', self.core.discover()['revision'])

    def stored(self):
        return self.agent.store.read()[1]

    BUILT = {}  # Git store only: each fixture is built once and copied for every operation in its row.

    def cell_fixture(self, addition, source, visible):
        if getattr(self.agent.store, 'is_postgres', False):
            return self.build_cell(addition, source, visible)  # a PostgreSQL workspace can't be copied; build it
        import shutil, tempfile
        key = (addition, source, visible)
        if key not in self.BUILT:
            cell = self.build_cell(addition, source, visible)
            keep = tempfile.mkdtemp(prefix='gizmo-cell-')
            shutil.copytree(self.root, keep, dirs_exist_ok=True)
            self.BUILT[key] = {'dir': keep, 'cell': cell, 'n': self.n, 'claim': self.claim, 'why': self.why,
                               'source': self.source}
            return cell
        built = self.BUILT[key]
        for child in self.root.iterdir():
            shutil.rmtree(child) if child.is_dir() else child.unlink()
        shutil.copytree(built['dir'], self.root, dirs_exist_ok=True)
        self.n, self.claim, self.why, self.source = built['n'], built['claim'], built['why'], built['source']
        self.core = Core(self.root, writable=True)
        self.e = Evolution(self.root, writable=True, can_execute=True, clock=lambda: self.tick[0])
        self.w = Evolution(self.root, writable=True, worker_id='worker-a', clock=lambda: self.tick[0])
        self.agent = Evolution(self.root, writable=True)
        return dict(built['cell'])

    def run_cell(self, addition, source, visible, operation):
        cell = self.cell_fixture(addition, source, visible)
        where = f'{addition}/{source}/{"visible" if visible else "withheld"}/{operation}'
        postgres = getattr(self.agent.store, 'is_postgres', False)
        row_gone = postgres and source == 'purged'  # the PostgreSQL purge deletes the records that cite the source
        # The Git store's purge rewrites Core history and remaps commit IDs only inside Core state, so every evolution
        # record pinned to an earlier revision (the candidate, claim sources, the rule's words) reads as changed: the
        # contract reads as withheld and evidence-bound writes refuse. That predates this change; the cell asserts it.
        stale = not postgres and source == 'purged'
        if stale:  # (rollback_domain needs no evidence; rename is a draft, refused as on a withheld contract)
            self.assertTrue(self.agent.query_domain('library', include_contract=True)['contract']['details_withheld'], where)
            visible = False
        pending = addition == 'provisional' and not row_gone  # a provisional record, in force or not
        in_force = addition == 'provisional' and source == 'live'
        confirmed, retired = addition == 'confirmed', addition == 'rolled_back'
        holds = addition != 'never'  # the fixture's own claim holds desk_note
        scheduled = Evolution(self.root, writable=True, unattended=True)
        fields = ['desk_note', 'stage', 'title'] if in_force or confirmed else ['stage', 'title']

        def refused(pattern, action):
            with self.assertRaisesRegex((ValueError, PermissionError), pattern, msg=where):
                action()

        def decide(decision):
            return lambda: self.review([{'addition_id': cell['addition'] or 'ca-none', 'decision': decision}])

        def review_refusal(decision):
            if not cell['addition'] or row_gone:
                return 'Unknown addition ID'
            if confirmed or retired:
                return 'already ' + ('confirmed' if confirmed else 'rolled back')
            if not visible:
                return 'withheld'
            return 'out of force' if decision == 'confirm' and source != 'live' else None

        def under_rule(action, changes=None):
            source = self.note('Your copy is ready.')
            cite = {'approval': 'standing', 'standing_rule': {'rule_id': cell['rule'], 'evidence': {'notice': source}}}
            if action == 'capture':
                return scheduled.capture_claim(self.op(), 'library', 'Salt Road', 'loan',
                                               {'title': 'Salt Road', 'stage': 'lent', 'desk_note': 'shelf'}, [source],
                                               self.rev(), **cite)['result']
            return scheduled.update_claim(self.op(), self.claim, [source], 'The desk says so', self.rev(),
                                          changes=changes, **cite)['result']

        def drafted(rename=False):
            gap = self.note('Library desk: rooms.')
            self.agent.capture_claim(self.op(), 'library', 'Tidal Atlas', 'room', 'East', [gap], self.rev())
            self.agent.nominate_domain(self.op(), 'library', 'Fictional gap', self.rev())
            contract = self.stored()['domains']['library']
            contract = contract['versions'][str(contract['active_version'])]['contract']
            loan = contract['predicates']['loan']
            string = {'value_type': 'string', 'cardinality': 'one', 'temporal': False}
            if rename:  # loan becomes lending, keeping only what the reviewed contract declares
                predicates = {**{k: v for k, v in contract['predicates'].items() if k != 'loan'}, 'lending': loan,
                              'branch': string, 'room': string}
                return self.draft({**contract, 'predicates': predicates, 'migrations': {'loan': {'predicate': 'lending'}}})
            return self.draft({**contract, 'predicates': {**contract['predicates'], 'branch': string, 'room': string,
                                                         'loan': {**loan, 'fields': {**loan['fields'], 'desk_note': NOTE}}}})

        blocked = retired  # a draft declaring desk_note would undo the owner's rollback; a provisional one is superseded
        unmoved = self.standing_without() if operation in ('add', 'roll_back', 'withdraw') else None
        if stale and operation == 'capture':
            # Saved, but its evidence reads as changed, so it is listed under gaps: neither matched nor provisional.
            claim = self.agent.capture_claim(self.op(), 'library', 'Salt Road', 'loan',
                                             {'title': 'Salt Road', 'stage': 'lent', 'desk_note': 'shelf'},
                                             [self.source], self.rev())['result']['claim_id']
            self.assertIn(claim, [gap['claim_id'] for gap in self.agent.query_domain('library')['gaps']], where)
        elif stale and operation in ('standing_capture', 'standing_update'):
            refused('withdrawn or changed', {'standing_capture': lambda: under_rule('capture'),
                                             'standing_update': lambda: under_rule('update', {'stage': 'ready'})}[operation])
        elif operation == 'add':
            allowed = visible and (addition == 'never' or (addition == 'provisional' and source != 'live'))
            action = lambda: self.add({'desk_note': NOTE}, fields, sources=[self.note('Library desk: desk notes.')])
            if allowed:
                new = action()['added'][0]['addition_id']
                self.assertEqual(self.contract()['provisional_fields']['loan']['desk_note']['addition_id'], new, where)
                if pending:
                    self.assertEqual(self.stored()['contract_additions'][cell['addition']]['status'], 'superseded', where)
            else:
                refused('withheld' if not visible else 'rolled back by the owner' if retired else
                        r"already declares 'desk_note'" + (r' \(provisional\)' if in_force else ''), action)
        elif operation in ('confirm', 'roll_back'):
            why = review_refusal(operation)
            if why:
                refused(why, decide(operation))
            else:
                before = self.stored()['domains']['library']['active_version']
                decide(operation)()
                entry = self.stored()['domains']['library']
                if operation == 'confirm':
                    version = entry['versions'][str(entry['active_version'])]
                    self.assertEqual((entry['active_version'], version['candidate_id']), (before + 1, cell['candidate']), where)
                    self.assertIn('desk_note', version['contract']['predicates']['loan']['fields'], where)
                else:
                    self.assertEqual(entry['active_version'], before, where)
                    self.assertIn(f'library:loan.desk_note', self.stored()['retired_contract_fields'], where)
                    refused('rolled back by the owner', lambda: self.add({'desk_note': NOTE}, ['stage', 'title'],
                                                                         sources=[self.note('Desk: again.')]))
        elif operation == 'capture':
            claim = self.agent.capture_claim(self.op(), 'library', 'Salt Road', 'loan',
                                             {'title': 'Salt Road', 'stage': 'lent', 'desk_note': 'shelf'},
                                             [self.source], self.rev())['result']['claim_id']
            read = self.read(claim)
            # Out of force (what it cites withdrawn), a provisional field keeps its label.
            expected = ('provisional_field' if in_force or (addition, source) == ('provisional', 'withdrawn') else
                        None if confirmed else 'rolled_back_field' if retired else 'object_fields')
            self.assertEqual(read.get('reason'), expected, where)
            self.assertEqual(read.get('provisional_fields'), ['desk_note'] if in_force else None, where)
        elif operation == 'standing_capture':
            if confirmed:
                claim = under_rule('capture')['claim_id']
                self.assertEqual((self.matched(claim), self.read(claim)['approval']), (True, 'standing'), where)
            else:
                refused('only the contract the owner has reviewed', lambda: under_rule('capture'))
        elif operation == 'standing_update':
            if confirmed or not holds:
                self.assertEqual(under_rule('update', {'stage': 'ready'})['approval'], 'standing', where)
            else:
                refused('only the contract the owner has reviewed', lambda: under_rule('update', {'stage': 'ready'}))
        elif operation == 'rollback_domain':
            # An operator restores the first, bootstrapped version (no candidate, so never withheld).
            # Never refused because of additions: it is the way out of a withheld contract. A field waiting for the
            # owner is superseded, not carried onto a version it was never added to.
            result = self.e.rollback_domain(self.op(), 'library', 1, 'Fictional operator rollback', self.rev())['result']
            self.assertEqual(self.stored()['domains']['library']['active_version'], 1, where)
            self.assertEqual(result.get('superseded_additions', []), [cell['addition']] if pending else [], where)
            if pending:
                self.assertEqual(self.stored()['contract_additions'][cell['addition']]['status'], 'superseded', where)
            if retired and not stale:
                self.assertEqual(self.read().get('reason'), 'rolled_back_field', where)
        elif operation == 'rename' and not visible:
            before = self.stored()['domains']['library']['active_version']
            refused('source evidence is unavailable', lambda: drafted(rename=True))
            self.assertEqual(self.stored()['domains']['library']['active_version'], before, where)
        elif operation == 'rename':
            candidate, validation = drafted(rename=True)
            self.assertTrue(validation['passed'], where)  # a provisional field doesn't hold the predicate in place
            result = self.e.review_domain_change(self.op(), candidate, True, 'Fictional operator review', self.rev())['result']
            self.assertEqual(result.get('superseded_additions', []), [cell['addition']] if pending else [], where)
            self.assertEqual(self.read()['predicate'], 'lending', where)
            if True:
                if retired:  # the retired name follows the rename
                    self.assertIn(('lending', 'desk_note'), evolution_additions.retired(self.stored(), 'library'), where)
                    self.assertEqual(self.read().get('reason'), 'rolled_back_field', where)
                    refused('rolled back by the owner', lambda: self.add(
                        {'desk_note': NOTE}, ['stage', 'title'], predicate='lending', engine=scheduled,
                        sources=[self.note('Desk: again.')]))
        elif operation in ('draft', 'promote') and not visible:
            # Evaluation pins the evidence the contract rests on; while it is withdrawn, no draft is evaluated, so
            # nothing can be promoted over a withheld contract this way either.
            before = self.stored()['domains']['library']['active_version']
            refused('source evidence is unavailable', drafted)
            self.assertEqual(self.stored()['domains']['library']['active_version'], before, where)
        elif operation in ('draft', 'promote'):
            candidate, validation = drafted()
            self.assertEqual(validation['passed'], not blocked, where)
            self.assertEqual(bool(validation.get('provisional_additions_declared')), blocked, where)
            if operation == 'promote':
                promote = lambda: self.e.review_domain_change(self.op(), candidate, True, 'Fictional operator review', self.rev())
                if blocked:
                    refused('provisional_additions_declared', promote)
                else:
                    result = promote()['result']
                    self.assertEqual(result['status'], 'promoted', where)
                    self.assertEqual(result.get('superseded_additions', []), [cell['addition']] if pending else [], where)
        elif operation == 'withdraw':
            if not holds or source != 'live':
                self.assertTrue(addition == 'never' or source != 'live', where)  # nothing live to withdraw
            else:
                self.withdraw(cell['source'])
                contract = self.agent.query_domain('library', include_contract=True)['contract']
                if visible:
                    self.assertNotIn('provisional_fields', contract, where)
                    if confirmed:
                        self.assertIn('desk_note', contract['contract']['predicates']['loan']['fields'], where)
                    if retired:
                        self.assertEqual(contract['rolled_back_fields'], {'loan': ['desk_note']}, where)
                self.assertEqual(self.read().get('reason'), None if confirmed else
                                 'rolled_back_field' if retired else 'provisional_field', where)
        elif operation == 'purge':
            self.core.store.purge_withdrawn()
            state = self.stored()
            if retired:
                self.assertIn('library:loan.desk_note', state['retired_contract_fields'], where)
                refused('rolled back by the owner|withheld', lambda: self.add({'desk_note': NOTE}, ['stage', 'title'],
                                                                              sources=[self.note('Desk: again.')]))
            entry = state['domains']['library']
            version = entry['versions'][str(entry['active_version'])]
            if postgres and not visible:
                # The withheld candidate's source was purged too, so its versions are scrubbed, the confirmed one
                # included: it kept the candidate link.
                self.assertEqual(version.get('source_status'), 'withdrawn', where)
            elif confirmed:
                self.assertIn('desk_note', version['contract']['predicates']['loan']['fields'], where)
            if addition == 'provisional':
                rows = state.get('contract_additions', {})
                self.assertEqual(cell['addition'] in rows, not (postgres and source != 'live'), where)
        if unmoved is not None:
            self.assertEqual(self.standing_without(), unmoved, f'{where}: a claim without the field moved')
        self.assert_invariant(where)
        self.assert_exit(where)

    def test_a_retired_name_follows_a_rename(self):
        addition = self.add({'desk_note': NOTE})['added'][0]['addition_id']
        self.update({'desk_note': 'hold'})
        self.review([{'addition_id': addition, 'decision': 'roll_back'}])
        self.agent.capture_claim(self.op(), 'library', 'Tidal Atlas', 'branch', 'North', [self.source], self.rev())
        string = {'value_type': 'string', 'cardinality': 'one', 'temporal': False}
        candidate, validation = self.draft({'predicates': {'lending': LOAN['predicates']['loan'], 'copies':
                                            LOAN['predicates']['copies'], 'branch': string},
                                            'migrations': {'loan': {'predicate': 'lending'}}})
        self.assertTrue(validation['passed'])
        self.e.review_domain_change(self.op(), candidate, True, 'Fictional operator review', self.rev())
        self.assertEqual(self.contract()['rolled_back_fields'], {'lending': ['desk_note']})
        self.assertEqual((self.read()['predicate'], self.read()['reason']), ('lending', 'rolled_back_field'))
        with self.assertRaisesRegex(ValueError, 'rolled back by the owner'):
            self.add({'desk_note': NOTE}, predicate='lending', engine=Evolution(self.root, writable=True, unattended=True))

    def test_a_retired_name_follows_a_rename_backwards_through_rollback_domain(self):
        self.agent.capture_claim(self.op(), 'library', 'Tidal Atlas', 'branch', 'North', [self.source], self.rev())
        string = {'value_type': 'string', 'cardinality': 'one', 'temporal': False}
        candidate, _ = self.draft({'predicates': {'lending': LOAN['predicates']['loan'], 'copies':
                                   LOAN['predicates']['copies'], 'branch': string},
                                   'migrations': {'loan': {'predicate': 'lending'}}})
        self.e.review_domain_change(self.op(), candidate, True, 'Fictional operator review', self.rev())
        addition = self.add({'desk_note': NOTE}, predicate='lending')['added'][0]['addition_id']
        self.review([{'addition_id': addition, 'decision': 'roll_back'}])
        self.e.rollback_domain(self.op(), 'library', 1, 'Back before the rename', self.rev())
        self.assertEqual(self.contract()['rolled_back_fields'], {'loan': ['desk_note']})
        with self.assertRaisesRegex(ValueError, 'rolled back by the owner'):
            self.add({'desk_note': NOTE}, engine=Evolution(self.root, writable=True, unattended=True))
        # The rename is kept apart from the version, so it holds even if the version's migrations are gone.
        state = self.stored()
        del state['domains']['library']['versions']['2']['contract']['migrations']
        self.assertIn(('loan', 'desk_note'), evolution_additions.retired(state, 'library'))

    def test_rollback_domain_supersedes_waiting_fields_and_a_rollback_beats_a_declaration(self):
        word = owner_word(self.core, 'Fixture agent: Keep the desk note? Fictional owner: Yes.')
        first = self.add({'desk_note': NOTE})['added'][0]['addition_id']
        self.review([{'addition_id': first, 'decision': 'confirm'}], **word)  # version 2 declares desk_note
        again = owner_word(self.core, 'Fixture agent: Note "hold"? Fictional owner: Yes.', word['approved_by'])
        self.update({'desk_note': 'hold'}, approval='explicit', **again)
        self.e.rollback_domain(self.op(), 'library', 1, 'Fictional operator rollback', self.rev())
        scheduled = Evolution(self.root, writable=True, unattended=True)
        readd = self.add({'desk_note': NOTE}, engine=scheduled,
                         sources=[self.note('Library desk: desk notes again.')])['added'][0]['addition_id']
        moved = self.e.rollback_domain(self.op(), 'library', 2, 'Back to the confirmed version', self.rev())['result']
        self.assertEqual(moved['superseded_additions'], [readd])
        self.assertTrue(self.matched())  # version 2 declares it, as the owner confirmed
        self.e.rollback_domain(self.op(), 'library', 1, 'Fictional operator rollback', self.rev())
        third = self.add({'desk_note': NOTE}, engine=scheduled,
                         sources=[self.note('Library desk: desk notes once more.')])['added'][0]['addition_id']
        self.review([{'addition_id': third, 'decision': 'roll_back'}])
        self.e.rollback_domain(self.op(), 'library', 2, 'Back to the confirmed version', self.rev())
        # Version 2 declares desk_note, but the owner's later rollback wins: no authority, no standing write, no re-add.
        self.assertEqual((self.matched(), self.read()['reason']), (False, 'rolled_back_field'))
        self.assertEqual(self.contract()['rolled_back_fields'], {'loan': ['desk_note']})
        rule = self.standing()
        source = self.note('Your copy is ready.')
        with self.assertRaisesRegex(PermissionError, 'does not declare'):
            scheduled.capture_claim(self.op(), 'library', 'Quiet Harbor', 'loan',
                                    {'title': 'Quiet Harbor', 'stage': 'ready', 'desk_note': 'later'}, [source], self.rev(),
                                    approval='standing', standing_rule={'rule_id': rule, 'evidence': {'notice': source}})
        self.assert_invariant('rollback_domain')

    def test_a_withheld_contract_with_a_waiting_field_has_a_way_out(self):
        cell = self.build_cell('provisional', 'live', visible=False)
        for decision in ('confirm', 'roll_back'):
            with self.assertRaisesRegex(ValueError, 'withheld'):
                self.review([{'addition_id': cell['addition'], 'decision': decision}])
        self.assert_exit('withheld with a waiting field')

    def test_an_add_after_evaluation_leaves_the_draft_promotable(self):
        self.agent.capture_claim(self.op(), 'library', 'Tidal Atlas', 'branch', 'North', [self.source], self.rev())
        branch = {'value_type': 'string', 'cardinality': 'one', 'temporal': False}
        candidate, validation = self.draft({'predicates': {**LOAN['predicates'], 'branch': branch}})
        self.assertTrue(validation['passed'])
        self.add({'desk_note': NOTE}, engine=Evolution(self.root, writable=True, unattended=True))
        self.assertEqual(self.e.review_domain_change(self.op(), candidate, True, 'Fictional operator review',
                                                     self.rev())['result']['status'], 'promoted')
        self.assertIn('desk_note', self.contract()['provisional_fields']['loan'])

    def test_an_add_leaves_an_equal_owner_claim_without_the_field_matched(self):
        word = owner_word(self.core, 'Fixture agent: Ready, and a desk note? Fictional owner: Yes.')
        self.update({'stage': 'ready'}, approval='explicit', **word)
        other = self.agent.capture_claim(self.op(), 'library', 'Tidal Atlas', 'loan',
                                         {**VALUE, 'stage': 'lent', 'desk_note': 'hold'}, [self.source], self.rev(),
                                         approval='explicit', **word)['result']['claim_id']
        self.assertEqual((self.matched(), self.read(other)['reason']), (True, 'object_fields'))
        self.add({'desk_note': NOTE}, engine=Evolution(self.root, writable=True, unattended=True))
        self.assertEqual((self.matched(), self.read(other)['reason']), (True, 'provisional_field'))

    def test_a_claim_holding_a_provisional_field_never_takes_part_in_ranking(self):
        # The seventh review's blocker: an owner-approved claim that outranked rivals only while its field waited.
        # Now no owner-approved claim holds an unreviewed field, and a claim that holds one is outside the conflict
        # group from the start, so adding, rolling back, superseding or withdrawing never moves a rival.
        self.add({'desk_note': NOTE})
        word = owner_word(self.core, 'Fixture agent: Is it ready, with the desk note? Fictional owner: Yes.')
        with self.assertRaises(PermissionError):
            self.agent.capture_claim(self.op(), 'library', 'Tidal Atlas', 'loan', {**VALUE, 'desk_note': 'hold'},
                                     [self.source], self.rev(), approval='explicit', **word)
        holder = self.agent.capture_claim(self.op(), 'library', 'Tidal Atlas', 'loan',
                                          {**VALUE, 'stage': 'ready', 'desk_note': 'hold'}, [self.source],
                                          self.rev())['result']['claim_id']
        self.assertEqual((self.read(holder)['reason'], self.matched()), ('provisional_field', True))
        addition = self.contract()['provisional_fields']['loan']['desk_note']['addition_id']
        self.review([{'addition_id': addition, 'decision': 'roll_back'}])
        self.assertEqual((self.read(holder)['reason'], self.matched()), ('rolled_back_field', True))

    def test_an_owner_approved_dated_claim_keeps_its_dates_while_it_holds_a_provisional_field(self):
        stay = {'predicates': {'stay': {'value_type': 'object', 'cardinality': 'one', 'temporal': True,
                                        'fields': {'room': 'string'}, 'required': ['room']}}}
        self.e.bootstrap_domain(self.op(), 'lodging', stay, 'Reviewed fictional contract', self.rev())
        word = owner_word(self.core, 'Fixture agent: Room 4 from March, with a desk note? Fictional owner: Yes.')
        self.agent.capture_claim(self.op(), 'lodging', 'Fictional guest', 'stay', {'room': '4', 'desk_note': 'quiet'},
                                 [self.source], self.rev(), effective_from='2026-03-01', approval='explicit', **word)
        self.agent.add_to_contract(self.op(), 'lodging', 'stay', 'Stays keep a desk note', [self.why], ['room'],
                                   self.rev(), fields={'desk_note': NOTE})
        with self.assertRaisesRegex(PermissionError, 'holds a value the user approved'):
            self.agent.capture_claim(self.op(), 'lodging', 'Fictional guest', 'stay', {'room': '9'}, [self.source],
                                     self.rev(), effective_from='2026-03-01')

    def test_update_claim_refuses_a_rolled_back_field_even_where_the_version_declares_it(self):
        word = owner_word(self.core, 'Fixture agent: Keep the desk note? Fictional owner: Yes.')
        first = self.add({'desk_note': NOTE})['added'][0]['addition_id']
        self.review([{'addition_id': first, 'decision': 'confirm'}], **word)  # version 2 declares desk_note
        self.e.rollback_domain(self.op(), 'library', 1, 'Fictional operator rollback', self.rev())
        again = self.add({'desk_note': NOTE}, sources=[self.note('Desk: again.')])['added'][0]['addition_id']
        self.review([{'addition_id': again, 'decision': 'roll_back'}])
        self.e.rollback_domain(self.op(), 'library', 2, 'Back to the confirmed version', self.rev())
        self.assertIn('desk_note', self.contract()['contract']['predicates']['loan']['fields'])
        with self.assertRaisesRegex(ValueError, "desk_note on 'loan', which the owner rolled back"):
            self.update({'desk_note': 'hold'})

    def test_setting_a_rolled_back_field_to_null_removes_it_from_the_claim(self):
        addition = self.add({'desk_note': NOTE})['added'][0]['addition_id']
        self.update({'desk_note': 'hold'})
        self.review([{'addition_id': addition, 'decision': 'roll_back'}])
        self.assertEqual(self.read()['reason'], 'rolled_back_field')
        self.update({'desk_note': None})
        self.assertEqual(self.read()['value'], VALUE)
        self.assertTrue(self.matched())

    def test_a_claim_holding_a_provisional_field_is_held_back_in_its_cardinality_group(self):
        addition = self.add({'desk_note': NOTE})['added'][0]['addition_id']
        rival = self.agent.capture_claim(self.op(), 'library', 'Tidal Atlas', 'loan',
                                         {'title': 'Tidal Atlas', 'stage': 'returned', 'desk_note': 'late'},
                                         [self.note('Desk: returned.')], self.rev())['result']['claim_id']
        # The rival takes part in the group but is the one held back: the matched claim stays matched.
        held = next(c for c in self.agent.query_domain('library')['provisional'] if c['claim_id'] == rival)
        self.assertEqual((held['reason'], held['cardinality_conflict'], self.matched()), ('provisional_field', True, True))
        # Short rows say so too: which fields are unreviewed, and that the claim is held back in a conflict.
        short = next(c for c in self.agent.query_domain('library', detail='summary', value_fields=['stage'])['provisional']
                     if c['claim_id'] == rival)
        self.assertEqual((short['reason'], short['provisional_fields'], short['cardinality_conflict'], short['value']),
                         ('provisional_field', ['desk_note'], True, held['value']))
        # Once desk_note is reviewed the two would tie and both leave matches, so the confirm is refused whole.
        with self.assertRaisesRegex(ValueError, f'out of matches: {self.claim}.*Nothing was saved'):
            self.review([{'addition_id': addition, 'decision': 'confirm'}])
        self.assertEqual((self.contract()['version'], self.matched()), (1, True))
        self.agent.retire_claims(self.op(), [{'claim_id': rival}], 'Fictional duplicate', self.rev())
        self.review([{'addition_id': addition, 'decision': 'confirm'}])
        self.assertEqual((self.contract()['version'], self.matched()), (2, True))

    def shelved(self, value):
        """A matched dated claim, a provisional desk_note, and a later-dated claim holding value: (addition, later)."""
        shelf = {'predicates': {'place': {'value_type': 'object', 'cardinality': 'one', 'temporal': True,
                                          'fields': {'shelf': 'string', 'row': 'string'}, 'required': ['shelf']}}}
        self.e.bootstrap_domain(self.op(), 'archive', shelf, 'Reviewed fictional contract', self.rev())
        self.first = self.agent.capture_claim(self.op(), 'archive', 'Tidal Atlas', 'place', {'shelf': 'A1'},
            [self.note('Desk: shelf A1.')], self.rev(), effective_from='2026-01-05')['result']['claim_id']
        addition = self.shelve({'desk_note': NOTE}, [self.why])['added'][0]['addition_id']
        later = self.agent.capture_claim(self.op(), 'archive', 'Tidal Atlas', 'place', value,
            [self.note('Desk: later shelf.')], self.rev(), effective_from='2026-02-01')['result']['claim_id']
        return addition, later

    def shelve(self, fields, sources):
        return self.agent.add_to_contract(self.op(), 'archive', 'place', 'Shelves need a desk note', sources,
                                          ['row', 'shelf'], self.rev(), fields=fields)['result']

    def shelf_now(self):
        found = self.agent.query_domain('archive')
        return [c['claim_id'] for c in found['matches']], {c['claim_id']: c['reason'] for c in found['provisional']}

    def test_no_state_of_an_addition_moves_a_claim_in_or_out_of_its_group(self):
        # Whether the later claim closes the matched one depends on whether it fits, never on the addition's state.
        for label, value, closes in (('fits', {'shelf': 'B2', 'desk_note': 'hold'}, True),
                                     ('wrong type for the field', {'shelf': 'B2', 'desk_note': 5}, False),
                                     ('wrong type elsewhere', {'shelf': 'B2', 'row': 5, 'desk_note': 'hold'}, False),
                                     ('another undeclared field', {'shelf': 'B2', 'desk_note': 'hold', 'lamp': 'x'}, False),
                                     ('a required field missing', {'desk_note': 'hold'}, False)):
            for steps in (('roll_back',), ('withdraw', 'roll_back'), ('withdraw', 'add_again', 'roll_back')):
                with self.subTest(label, steps=steps):
                    self.setUp()
                    addition, later = self.shelved(value)
                    before, reasons = self.shelf_now()
                    self.assertEqual(before, [] if closes else [self.first])
                    self.assertEqual(reasons[later], 'provisional_field' if closes else 'object_fields')
                    for step in steps:
                        if step == 'withdraw':
                            self.core.withdraw_input(self.op(), self.why['source_id'], 'Fictional withdrawal',
                                                     self.core.discover()['revision'])
                        elif step == 'add_again':
                            again = [self.note('Desk: shelves still need a note.')]
                            # Another type would change which claims fit, so it is refused.
                            with self.assertRaisesRegex(ValueError, 'Add it again with that type'):
                                self.shelve({'desk_note': 'number'}, again)
                            addition = self.shelve({'desk_note': NOTE}, again)['added'][0]['addition_id']
                        else:
                            self.review([{'addition_id': addition, 'decision': 'roll_back'}])
                        self.assertEqual(self.shelf_now()[0], before, step)
                    self.assertEqual(self.shelf_now()[1][later], 'rolled_back_field')

    def test_a_name_like_a_rolled_back_one_needs_not_same_as(self):
        addition = self.add({'desk_note': NOTE})['added'][0]['addition_id']
        self.review([{'addition_id': addition, 'decision': 'roll_back'}])
        with self.assertRaisesRegex(ValueError, "'desk_notes' looks like desk_note.*the owner rolled back.*not_same_as"):
            self.add({'desk_notes': NOTE})
        self.assertEqual(len(self.add({'desk_notes': NOTE}, not_same_as=['desk_note'])['added']), 1)

    def test_a_provisional_field_never_displaces_a_claim_the_owner_approved(self):
        self.add({'desk_note': NOTE}, engine=Evolution(self.root, writable=True, unattended=True))
        approved = self.agent.capture_claim(self.op(), 'library', 'Quiet Harbor', 'loan',
                                            {'title': 'Quiet Harbor', 'stage': 'ready'}, [self.source], self.rev(),
                                            approval='explicit', **owner_word(self.core, 'Fixture agent: Quiet Harbor is ready? Fictional owner: Yes.'))['result']['claim_id']
        rival = self.agent.capture_claim(self.op(), 'library', 'Quiet Harbor', 'loan',
                                         {'title': 'Quiet Harbor', 'stage': 'lost', 'desk_note': 'gone'},
                                         [self.note('Desk: lost.')], self.rev())['result']['claim_id']
        view = self.agent.query_domain('library')
        self.assertIn(approved, [c['claim_id'] for c in view['matches']])
        held = next(c for c in view['provisional'] if c['claim_id'] == rival)
        self.assertEqual((held['reason'], held['cardinality_conflict']), ('provisional_field', True))

    def test_a_provisional_field_on_the_current_dated_claim_still_closes_the_earlier_one(self):
        place = {'predicates': {'place': {'value_type': 'object', 'cardinality': 'one', 'temporal': True,
                                          'fields': {'shelf': 'string'}, 'required': ['shelf']}}}
        self.e.bootstrap_domain(self.op(), 'archive', place, 'Reviewed fictional contract', self.rev())
        def dated(shelf, day):
            return self.agent.capture_claim(self.op(), 'archive', 'Tidal Atlas', 'place', {'shelf': shelf},
                                            [self.note(f'Desk: shelf {shelf}.')], self.rev(),
                                            effective_from=day)['result']['claim_id']
        earlier, current = dated('A1', '2026-01-05'), dated('B2', '2026-02-01')
        def view():
            found = self.agent.query_domain('archive', include_history=True)
            return ([c['claim_id'] for c in found['matches']], {c['claim_id']: c for c in found['provisional']},
                    [c['claim_id'] for c in found['history']])
        self.assertEqual(view()[0], [current])
        self.agent.add_to_contract(self.op(), 'archive', 'place', 'Shelves need a desk note', [self.why], ['shelf'],
                                   self.rev(), fields={'desk_note': NOTE})
        self.agent.update_claim(self.op(), current, [self.note('Desk: hold it.')], 'Desk note', self.rev(),
                                changes={'desk_note': 'hold'})
        matches, provisional, history = view()
        # The current claim is labelled, never matched; the earlier one stays closed, in history.
        self.assertEqual(matches, [])
        self.assertEqual(provisional[current]['reason'], 'provisional_field')
        self.assertIn(earlier, history)
        self.assertNotIn(earlier, provisional)
        # Withdrawing what the field cites leaves it out of force but labelled: the earlier claim stays closed.
        self.core.withdraw_input(self.op(), self.why['source_id'], 'Fictional withdrawal', self.core.discover()['revision'])
        matches, provisional, history = view()
        self.assertEqual((matches, provisional[current]['reason']), ([], 'provisional_field'))
        self.assertIn(earlier, history)

    def test_an_unattended_addition_never_blocks_the_owner_updating_their_claim(self):
        approved = self.agent.capture_claim(self.op(), 'library', 'Quiet Harbor', 'loan',
                                            {'title': 'Quiet Harbor', 'stage': 'ready', 'desk_note': 'shelf 4'},
                                            [self.source], self.rev(), approval='explicit',
                                            **owner_word(self.core, 'Fixture agent: Quiet Harbor is ready? Fictional owner: Yes.'))['result']['claim_id']
        self.add({'desk_note': NOTE}, engine=Evolution(self.root, writable=True, unattended=True))
        word = owner_word(self.core, 'Fixture agent: Quiet Harbor went out? Fictional owner: Yes, it is out.')
        # The owner's claim already held desk_note under their own word: their update of stage goes through.
        self.update({'stage': 'out'}, claim=approved, approval='explicit', **word)
        self.assertEqual(self.read(approved)['value']['stage'], 'out')
        # A changed desk_note would rest their approval on the unreviewed field: refused, with a route that works.
        word = owner_word(self.core, 'Fixture agent: New desk note? Fictional owner: Yes, shelf 5.')
        with self.assertRaisesRegex(PermissionError, r'set it to null to remove it') as refused:
            self.update({'desk_note': 'shelf 5'}, claim=approved, approval='explicit', **word)
        self.assertNotIn("approval='none'", str(refused.exception))
        self.update({'desk_note': None}, claim=approved, approval='explicit', **word)
        self.assertNotIn('desk_note', self.read(approved)['value'])

    def test_a_nested_addition_never_changes_the_draft_assignment_or_supersedes_a_waiting_draft(self):
        unattended = Evolution(self.root, writable=True, unattended=True)
        self.agent.capture_claim(self.op(), 'library', 'Tidal Atlas', 'branch', 'North', [self.source], self.rev())
        self.agent.nominate_domain(self.op(), 'library', 'Fictional gap', self.rev())
        version = self.e.store.read()[1]['jobs'][self.w.list_evolution_work()['eligible'][-1]['work_id']]['spec']['version']
        candidate, validation = self.draft(_promotion_contract('flat', 'unrelated'))
        self.assertTrue(validation['passed'])
        self.add({'notice': LINK}, engine=unattended)  # nested, held by no claim
        unattended.nominate_domain(self.op(), 'library', 'Fictional gap', self.rev())
        self.assertEqual(self.agent.query_domain('library')['version'], 1)
        promoted = self.e.review_domain_change(self.op(), candidate, True, 'Fictional operator review', self.rev())['result']
        self.assertEqual((version, promoted['status']), (3, 'promoted'))

    def test_review_records_its_writer_and_needs_trusted_words(self):
        addition = self.add({'desk_note': NOTE})['added'][0]['addition_id']
        # Words saved without a trust level are untrusted: they never approve, whatever they say.
        heard = self.note('Fictional owner: Yes, keep the desk note.')
        with self.assertRaisesRegex(ValueError, 'only trusted words the user wrote can approve'):
            self.review([{'addition_id': addition, 'decision': 'confirm'}],
                        approved_by=owner_word(self.core)['approved_by'], approval_sources=[heard])
        self.review([{'addition_id': addition, 'decision': 'roll_back'}])
        state = self.stored()
        record = next(r for r in state['contract_approvals'].values() if r.get('decision') == 'roll_back')
        self.assertIn('agent', record['writer'])
        self.assertIn('agent', state['retired_contract_fields']['library:loan.desk_note']['writer'])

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
# roll it back (R), confirm it (F), withdraw its cited source (W), draft and promote declaring it (D), the same
# through a rename migration (M), a rename that leaves the field out (N), rollback_domain to the first version (K)
# and to the newest one (J). Each order is its own test, so it runs on both stores.
ORDERS = ['JFWCDRUMKAN', 'KDNWAMUJRCF', 'URNCAFWKJMD', 'ACMDFNJKURW', 'KFRCMWJNAUD', 'UNRDJMKAWFC', 'MWKNFDCUARJ',
          'AWRJDUFKNMC', 'FDUJMCWARNK', 'JACNMKRDWUF', 'RKFAUMNCJWD', 'MNCUDKRJFAW', 'MCKWUJFADRN', 'NFKADUWCJMR']


def _in_order(order):
    def test(self):
        self.run_in_order(order)
    return test


for _order in ORDERS:
    setattr(ContractAdditionTests, f'test_the_invariant_holds_in_order_{_order}', _in_order(_order))


# The table's axes. Addition: never added, provisional, confirmed, rolled back; its cited source: live, withdrawn
# (a provisional one is then out of force) or purged; the contract in force: visible or withheld. Operations: add,
# confirm, roll back, capture, standing capture, standing update, draft, promote, withdraw, purge, rollback_domain
# (to the first version) and rename (a promoted draft migrating loan to lending, declaring only reviewed fields).
STATES = [('never', 'live')] + [(a, s) for a in ('provisional', 'confirmed', 'rolled_back') for s in ('live', 'withdrawn', 'purged')]
OPERATIONS = ['add', 'confirm', 'roll_back', 'capture', 'standing_capture', 'standing_update', 'draft', 'promote',
              'withdraw', 'purge', 'rollback_domain', 'rename']


def _cell(addition, source, visible, operation):
    def test(self):
        self.run_cell(addition, source, visible, operation)
    return test


for (_addition, _source) in STATES:
    for _visible in (True, False):
        for _operation in OPERATIONS:
            setattr(ContractAdditionTests, f'test_table_{_addition}_{_source}_{"visible" if _visible else "withheld"}_{_operation}',
                    _cell(_addition, _source, _visible, _operation))



# The promise: an agent's addition can neither block nor change a promotion. For each field shape (flat, nested,
# list, and a flat field on a temporal predicate), each draft (one that fails preservation, two that declare the
# added field, one unrelated to it), each set of claims holding the field (none; a holder on another subject; a
# holder and a rival in the matched claim's cardinality group) and each time the addition can happen, the
# nomination, the draft's spec, the evaluation, an unattended nominate_domain after it, the promotion and what the
# operator's checks see afterwards are the same as in the same workspace with no addition. Claims are compared by
# role, since IDs differ between workspaces.
PLACE = {'value_type': 'object', 'cardinality': 'one', 'temporal': True,
         'fields': {'title': 'string', 'stage': 'string'}, 'required': ['title', 'stage']}
PROMOTION_SHAPES = {
    # predicate spec, the added field, its type, and the values the holder and the rival hold
    'flat': (LOAN['predicates']['loan'], 'desk_note', NOTE, 'hold', 'late'),
    'nested': (LOAN['predicates']['loan'], 'notice', LINK, {'source_id': 'in-quiet', 'revision': 'r1', 'locator': 'line 1'},
               {'source_id': 'in-late', 'revision': 'r1', 'locator': 'line 2'}),
    'list': (LOAN['predicates']['loan'], 'tags', {'type': 'array', 'items': 'string', 'max_items': 8}, ['quiet'], ['late']),
    'temporal': (PLACE, 'desk_note', NOTE, 'hold', 'late'),
}


def _promotion_contract(shape, draft):
    spec, field, kind = PROMOTION_SHAPES[shape][:3]
    branch = {'value_type': 'string', 'cardinality': 'one', 'temporal': False}
    declared = {**spec, 'fields': {**spec['fields'], field: kind}}
    loan = {'fails_preservation': {**spec, 'fields': {'title': 'string'}, 'required': ['title']},
            'declares_the_field': declared, 'declares_only_the_field': declared, 'unrelated': spec}[draft]
    # declares_the_field also declares branch, so it resolves a claim that doesn't hold the field: evaluation can't
    # pass or fail on the field's holders alone. declares_only_the_field is the draft nominate_domain makes for them.
    extra = {'branch': branch} if draft in ('declares_the_field', 'unrelated') else {}
    return {'predicates': {**LOAN['predicates'], 'loan': loan, **extra}}


PROMOTION_DRAFTS = ('fails_preservation', 'declares_the_field', 'declares_only_the_field', 'unrelated')
PROMOTION_HOLDERS = ('none', 'holder', 'rival')
# none is the baseline. before_drafting adds before the domain is nominated; after_evaluation adds once the draft is
# evaluated and waits for the operator; out_of_force adds before drafting and withdraws what the addition cites
# before promotion, so a provisional field out of force is in the state the operator promotes. In every run an
# unattended connection calls nominate_domain after evaluation, as an agent would after adding.
PROMOTION_TIMINGS = ('none', 'before_drafting', 'after_evaluation', 'out_of_force')
_PROMOTION_BASELINES = {}


def _promotion_outcome(test, shape, draft, holders, timing):
    test.setUp()  # a fresh workspace each run; cleanups stack
    spec, field, kind, held, rival_held = PROMOTION_SHAPES[shape]
    dated = spec['temporal']
    if dated:  # the matched claim, dated, on a loan predicate that is temporal
        reviewed = {'predicates': {**LOAN['predicates'], 'loan': spec}}
        test.e.bootstrap_domain(test.op(), 'shelf', reviewed, 'Reviewed fictional contract', test.rev())
    domain = 'shelf' if dated else 'library'
    roles = {}
    def capture(role, subject, predicate, value, day=None):
        roles[test.agent.capture_claim(test.op(), domain, subject, predicate, value, [test.note(f'Desk: {role}.')],
                                       test.rev(), **({'effective_from': day} if day else {}))['result']['claim_id']] = role
    if dated:
        capture('matched', 'Tidal Atlas', 'loan', VALUE, '2026-01-05')
    else:
        roles[test.claim] = 'matched'
    if holders != 'none':
        capture('holder', 'Quiet Harbor', 'loan', {'title': 'Quiet Harbor', 'stage': 'ready', field: held},
                '2026-01-05' if dated else None)
    capture('branch', 'Tidal Atlas', 'branch', 'North')
    if holders == 'rival':  # the matched claim's group, another stage, and the field (on a dated predicate, later)
        capture('rival', 'Tidal Atlas', 'loan', {'title': 'Tidal Atlas', 'stage': 'returned', field: rival_held},
                '2026-02-01' if dated else None)
    unattended = Evolution(test.root, writable=True, unattended=True)
    add = lambda: unattended.add_to_contract(test.op(), domain, 'loan', 'Loans should keep a desk detail', [test.why],
                                             ['stage', 'title'], test.rev(), fields={field: kind})
    if timing in ('before_drafting', 'out_of_force'):
        add()
    nominated = test.agent.nominate_domain(test.op(), domain, 'Fictional gaps', test.rev())['result']['status']
    work = test.w.list_evolution_work()['eligible'][-1]['work_id']
    spec_version = test.e.store.read()[1]['jobs'][work]['spec']['version']
    try:
        candidate, validation = test.draft(_promotion_contract(shape, draft))
    except ValueError as error:  # e.g. a nested field in a version 3 assignment: refused with or without additions
        candidate, validation = None, {'passed': None, 'lost_claim_ids': [], 'resolved_claim_ids': [], 'refused': str(error)}
    if timing == 'after_evaluation':
        add()
    renominated = unattended.nominate_domain(test.op(), domain, 'Fictional gaps', test.rev())['result']['status']
    if timing == 'out_of_force':
        test.core.withdraw_input(test.op(), test.why['source_id'], 'Fictional withdrawal', test.core.discover()['revision'])
    try:
        if candidate is None:
            raise ValueError(validation['refused'])
        result = test.e.review_domain_change(test.op(), candidate, True, 'Fictional operator review', test.rev())['result']
        promotion = (result['status'], sorted(roles[c] for c in (result.get('validation') or {}).get('lost_claim_ids', [])))
    except (ValueError, PermissionError) as error:
        promotion = (type(error).__name__, str(error))
    _, state = test.e.store.read()
    owner_view = test.e._view(state, domain, owner_only=True)[0]
    view = test.agent.query_domain(domain)
    return {'nominated': nominated, 'spec_version': spec_version, 'passed': validation['passed'],
            'lost': sorted(roles[c] for c in validation['lost_claim_ids']),
            'resolved': sorted(roles[c] for c in validation['resolved_claim_ids']),
            'renominated': renominated, 'promotion': promotion,
            'checked': sorted(roles[c['claim_id']] for c in owner_view if 'closed_by' not in c),
            'matches': sorted(roles[c['claim_id']] for c in view['matches'])}


def _promotion_cell(shape, draft, holders, timing):
    def test(self):
        key = (type(self).__name__, shape, draft, holders)
        if key not in _PROMOTION_BASELINES:
            _PROMOTION_BASELINES[key] = _promotion_outcome(self, shape, draft, holders, 'none')
        baseline = _PROMOTION_BASELINES[key]
        # The baseline is what the operator's checks decide with no addition at all.
        self.assertEqual(bool(baseline['passed']), baseline['promotion'][0] == 'promoted', baseline)
        if draft == 'fails_preservation' or (draft == 'declares_only_the_field' and holders == 'none'):
            self.assertFalse(baseline['passed'], baseline)
        if draft == 'unrelated':
            self.assertTrue(baseline['passed'], baseline)
        outcome = _promotion_outcome(self, shape, draft, holders, timing)
        if holders == 'rival' and shape == 'temporal':
            # Readers see the later-dated rival take part in its group (labelled, never matched): it closes the
            # matched claim, so only the matched claim's own reader standing may differ while the field is unsettled.
            # In a conflict a holder is always the one held back, so elsewhere readers see exactly the baseline.
            outcome = {**outcome, 'matches': [r for r in outcome['matches'] if r != 'matched']}
            baseline = {**baseline, 'matches': [r for r in baseline['matches'] if r != 'matched']}
        self.assertEqual(outcome, baseline)
    return test


for _shape in PROMOTION_SHAPES:
    for _draft in PROMOTION_DRAFTS:
        for _holders in PROMOTION_HOLDERS:
            for _timing in PROMOTION_TIMINGS[1:]:
                setattr(ContractAdditionTests,
                        f'test_promotion_ignores_an_addition_{_shape}_{_draft}_{_holders}_{_timing}',
                        _promotion_cell(_shape, _draft, _holders, _timing))


# The class, not the case: nominating, drafting, evaluating and promoting never read the provisional overlay, so a
# path added later cannot let an addition reach them.
DRAFTING_PATHS = {'_nominate', '_draft_version', '_job', '_worker_contract', '_sampled_draft', '_validate_candidate',
                  '_fingerprint', '_candidate_available', 'get_evolution_work', 'submit_evolution_result',
                  'review_domain_change', 'list_evolution_work', 'claim_evolution_work'}


class DraftingNeverReadsTheOverlay(unittest.TestCase):
    rev, op = (getattr(test_evolution.EvolutionTests, name) for name in ('rev', 'op'))

    def test_drafting_evaluation_and_promotion_never_read_provisional_fields(self):
        import inspect
        reads = []
        real_active, real_overlaid = Evolution._active, evolution_additions.overlaid
        def caller():
            return [frame.function for frame in inspect.stack()[2:] if frame.function in DRAFTING_PATHS]
        def active(engine, state, domain):
            reads.extend(caller())
            return real_active(engine, state, domain)
        def overlaid(state, domain, version, withdrawn=frozenset(), provisional=True):
            if provisional:
                reads.extend(caller())
            return real_overlaid(state, domain, version, withdrawn, provisional)
        ContractAdditionTests.setUp(self)
        unattended = Evolution(self.root, writable=True, unattended=True)
        ContractAdditionTests.add(self, {'desk_note': NOTE, 'notice': LINK,
                                         'tags': {'type': 'array', 'items': 'string', 'max_items': 8}}, engine=unattended)
        ContractAdditionTests.update(self, {'desk_note': 'hold'})
        self.agent.capture_claim(self.op(), 'library', 'Tidal Atlas', 'branch', 'North', [self.source], self.rev())
        with patch.object(Evolution, '_active', active), patch.object(evolution_additions, 'overlaid', overlaid):
            self.agent.nominate_domain(self.op(), 'library', 'Fictional gaps', self.rev())
            candidate, validation = ContractAdditionTests.draft(self, _promotion_contract('flat', 'unrelated'))
            unattended.nominate_domain(self.op(), 'library', 'Fictional gaps', self.rev())
            self.e.review_domain_change(self.op(), candidate, True, 'Fictional operator review', self.rev())
        self.assertTrue(validation['passed'])
        self.assertEqual(reads, [])

    note = ContractAdditionTests.note


# PostgreSQL runs a slice, to keep its CI job inside its time limit: every cell where its behaviour differs from the
# Git store's (a purged source, whose records the PostgreSQL purge deletes; the purge column, which scrubs withheld
# versions to stubs; and the exits from a scrubbed contract), one representative row with every operation, and two
# orders. The Git store runs every cell and every order.
POSTGRES_ORDERS = ('JFWCDRUMKAN', 'NFKADUWCJMR')


def on_postgres(name):
    if name.startswith('test_promotion_ignores_an_addition_'):
        return name.rsplit('_addition_', 1)[1] in ('flat_declares_the_field_rival_after_evaluation',
                                                   'nested_unrelated_none_after_evaluation',
                                                   'temporal_declares_the_field_rival_before_drafting')
    if name.startswith('test_the_invariant_holds_in_order_'):
        return name.rsplit('_', 1)[1] in POSTGRES_ORDERS
    if not name.startswith('test_table_'):
        return True
    for (addition, source) in STATES:
        for visible in ('visible', 'withheld'):
            for operation in OPERATIONS:
                if name == f'test_table_{addition}_{source}_{visible}_{operation}':
                    return (operation == 'purge'
                            or (source == 'purged' and (visible == 'visible' or operation in ('confirm', 'capture',
                                                                                               'rollback_domain')))
                            or (addition, source, visible) == ('provisional', 'live', 'visible'))
    raise ValueError(name)


if __name__ == '__main__':
    unittest.main()
