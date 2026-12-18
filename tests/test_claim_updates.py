"""Field updates to a saved claim (DR-027, step 1). Fictional sources only."""
import copy
import json
import unittest

import test_evolution
from evolution import Evolution
from store import Conflict

LOAN = {'predicates': {'loan': {'value_type': 'object', 'cardinality': 'one', 'temporal': False,
    'fields': {'title': 'string', 'stage': 'string', 'shelf': 'string', 'checked_on': {'type': 'string', 'nullable': True}},
    'required': ['title', 'stage']}}}
VALUE = {'title': 'Tidal Atlas', 'stage': 'requested', 'shelf': 'A1', 'checked_on': None}


class ClaimUpdateTests(unittest.TestCase):
    rev, op, process = (getattr(test_evolution.EvolutionTests, name) for name in ('rev', 'op', 'process'))

    def setUp(self):
        test_evolution.EvolutionTests.setUp(self)
        # What an ordinary agent connection has: saves, without the operator's review tools.
        self.agent = Evolution(self.root, writable=True)

    def note(self, words, author='Reader'):
        self.n += 1
        saved = self.core.capture_input(operation_id=f'note-{self.n}', title='Fictional note', input_type='observation',
            content=words, author=author, captured='2026-12-04', coverage='full', tags=['fixture'],
            expected_revision=self.core.discover()['revision'])
        return {'source_id': saved['result']['source_id'], 'revision': saved['revision'], 'locator': 'line 1'}

    def loan(self, boot=True, value=VALUE):
        if boot:
            self.e.bootstrap_domain(self.op(), 'library', LOAN, 'Reviewed fictional contract', self.rev())
        return self.agent.capture_claim(self.op(), 'library', 'Tidal Atlas', 'loan', value, [self.source],
                                        self.rev())['result']['claim_id']

    def update(self, claim, changes, source=None, engine=None, **kwargs):
        return (engine or self.agent).update_claim(self.op(), claim, [source or self.note('It moved on.')],
            'The library said so', self.rev(), changes=changes, **kwargs)['result']

    def view(self, domain='library'):
        return self.agent.query_domain(domain)

    def read(self, claim, domain='library'):
        view = self.view(domain)
        return next(c for c in view['matches'] + view['provisional'] if c['claim_id'] == claim)

    def withdraw(self, source):
        self.core.withdraw_input(self.op(), source['source_id'], 'Fictional withdrawal', self.core.discover()['revision'])

    def row(self, claim):
        return self.e.store.read()[1]['claims'][claim]

    def test_update_changes_named_fields_and_keeps_sources_authors_and_history(self):
        claim = self.loan(); before = copy.deepcopy(self.row(claim)['versions'][0])
        source = self.note('Your copy is ready.', author='Library desk')
        result = self.update(claim, {'stage': 'ready'}, source, as_of='2026-12-04')
        self.assertEqual((result['claim_id'], result['version'], result['changed_fields']), (claim, 2, ['stage']))
        current = self.read(claim)
        self.assertEqual(current['value'], {**VALUE, 'stage': 'ready'})
        self.assertEqual(current['sources'], [self.source, source])
        self.assertEqual(current['original_authors'], ['Fixture source', 'Library desk'])
        # An update says nothing about whose say-so it rests on: it is not marked as the user's.
        self.assertEqual((current['origin'], current['protected'], current['authority']),
                         (before['origin'], False, 'provisional_claim'))
        self.assertNotIn('basis', current)
        stage = current['field_updates']['stage']
        self.assertEqual((stage['as_of'], stage['sources'], stage['reason'], stage['version']),
                         ('2026-12-04', [source], 'The library said so', 2))
        self.assertEqual(self.row(claim)['versions'][0], before)
        self.assertEqual(len(self.view()['matches']), 1)

    def test_second_update_replaces_only_the_support_of_the_fields_it_changes(self):
        claim = self.loan(); ready, shelved, lent = (self.note(w) for w in ('Ready.', 'Now on B2.', 'Lent.'))
        self.update(claim, {'stage': 'ready'}, ready)
        self.update(claim, {'shelf': 'B2'}, shelved)
        self.update(claim, {'stage': 'lent'}, lent)
        current = self.read(claim)
        self.assertEqual(current['sources'], [self.source, shelved, lent])
        self.assertEqual({k: v['version'] for k, v in current['field_updates'].items()}, {'shelf': 3, 'stage': 4})
        # The replaced stage's source no longer supports the claim, so withdrawing it changes nothing.
        self.withdraw(ready)
        self.assertEqual(self.read(claim)['value']['stage'], 'lent')

    def test_a_claim_with_the_users_correction_is_refused(self):
        claim = self.loan()
        self.e.correct_claim(self.op(), claim, {**VALUE, 'shelf': 'Mine'}, 'The user picked the shelf', self.rev())
        before = self.row(claim)
        with self.assertRaisesRegex(PermissionError, 'correct_claim'):
            self.update(claim, {'stage': 'ready'})
        self.assertEqual(self.row(claim), before)

    def test_a_correction_after_updates_drops_their_field_records(self):
        claim = self.loan(); self.update(claim, {'stage': 'ready'})
        self.e.correct_claim(self.op(), claim, {**VALUE, 'stage': 'ready', 'shelf': 'Mine'}, 'Shelf', self.rev())
        current = self.read(claim)
        self.assertNotIn('field_updates', current)
        self.assertNotIn('base_sources', current)
        self.assertEqual(current['sources'], [])

    def test_update_needs_an_ordinary_save_connection(self):
        claim = self.loan(); source = self.note('Ready.')
        for engine in (Evolution(self.root), self.w):
            with self.subTest(engine.worker_id), self.assertRaises(PermissionError):
                self.update(claim, {'stage': 'ready'}, source, engine=engine)

    def test_refusals_leave_the_claim_unchanged(self):
        claim = self.loan(); before = self.row(claim); source = self.note('Ready.')
        gone = self.note('Never mind.'); self.withdraw(gone)
        external = {'source_id': 'https://example.invalid/loan', 'revision': 'now', 'locator': 'line 1'}
        cases = {
            'unknown claim': lambda: self.update('cl-' + '0' * 24, {'stage': 'ready'}, source),
            'no change': lambda: self.update(claim, {'stage': 'requested'}, source),
            'no fields': lambda: self.update(claim, {}, source),
            'withdrawn source': lambda: self.update(claim, {'stage': 'ready'}, gone),
            'unverifiable source': lambda: self.update(claim, {'stage': 'ready'}, external),
            'undeclared field': lambda: self.update(claim, {'mood': 'calm'}, source),
            'wrong type': lambda: self.update(claim, {'stage': 3}, source),
            'too large': lambda: self.update(claim, {'shelf': 'x' * 2001}, source),
            'bad date': lambda: self.update(claim, {'stage': 'ready'}, source, as_of='2026-02-30'),
            'whole value for fields': lambda: self.update(claim, None, source, value='ready'),
            'both': lambda: self.update(claim, {'stage': 'ready'}, source, value='ready'),
            'neither': lambda: self.update(claim, None, source),
            'unknown entity': lambda: self.update(claim, {'shelf': 'ent-' + '0' * 16}, source),
        }
        for label, call in cases.items():
            with self.subTest(label), self.assertRaises(ValueError):
                call()
        self.assertEqual(self.row(claim), before)

    def test_single_value_claims_update_whole(self):
        claim = self.agent.capture_claim(self.op(), 'library', 'Reading room', 'opens_at', '09:00', [self.source],
                                         self.rev())['result']['claim_id']
        result = self.update(claim, None, value='10:00')
        self.assertEqual(result['changed_fields'], ['*'])
        self.assertEqual(self.read(claim)['value'], '10:00')

    def test_claims_in_a_domain_without_a_contract_take_new_fields(self):
        claim = self.loan(boot=False)
        self.update(claim, {'stage': 'lent', 'renewals': 1})
        self.assertEqual(self.read(claim)['value'], {**VALUE, 'stage': 'lent', 'renewals': 1})

    def test_a_claim_cites_at_most_sixteen_sources(self):
        claim = self.loan(boot=False)
        for index in range(15):
            self.update(claim, {f'mark_{index}': 'seen'})
        self.assertEqual(len(self.read(claim)['sources']), 16)
        with self.assertRaisesRegex(ValueError, 'at most 16'):
            self.update(claim, {'mark_15': 'seen'})
        self.update(claim, {'mark_0': 'seen again'})  # replacing a value replaces its source

    def test_withdrawing_a_source_the_claim_cites_hides_it_until_it_is_saved_again(self):
        claim = self.loan(); source = self.note('Private.')
        self.update(claim, {'stage': 'private-stage'}, source)
        self.withdraw(source)
        view = self.view()
        self.assertEqual(view['matches'] + view['provisional'], [])
        self.assertEqual([g['claim_id'] for g in view['gaps']], [claim])
        with self.assertRaisesRegex(ValueError, 'own source'):
            self.update(claim, {'stage': 'ready'})

    def test_update_replays_and_refuses_a_stale_revision(self):
        claim = self.loan(); source = self.note('Ready.'); stale = self.rev()
        args = ('same-op', claim, [source], 'Reason', stale)
        first = self.agent.update_claim(*args, changes={'stage': 'ready'})
        self.assertEqual(self.agent.update_claim(*args, changes={'stage': 'ready'}), first)
        self.assertEqual(len(self.row(claim)['versions']), 2)
        with self.assertRaises(Conflict):
            self.agent.update_claim('other-op', claim, [source], 'Reason', stale, changes={'stage': 'lent'})

    def test_routine_update_starts_no_model_work_but_replaces_open_drafts(self):
        claim = self.loan()
        # An undeclared predicate leaves a draft open for the domain.
        self.agent.capture_claim(self.op(), 'library', 'Tidal Atlas', 'binding', 'cloth', [self.source], self.rev())
        opened = [c for c in self.e.discover_evolution('library')['candidates'] if c['status'] == 'nominated']
        self.assertEqual(len(opened), 1)
        self.update(claim, {'stage': 'ready'})
        after = self.e.discover_evolution('library')['candidates']
        self.assertEqual([c['status'] for c in after if c['candidate_id'] == opened[0]['candidate_id']], ['superseded'])
        self.assertEqual(sum(c['status'] == 'nominated' for c in after), 1)
        # The owner keeps the contract; the gap stays, and a later stage change does not reopen it.
        candidate = next(c['candidate_id'] for c in after if c['status'] == 'nominated')
        self.process({'contract': LOAN, 'rationale': 'Fictional draft that resolves nothing.'})
        self.process({'candidate_id': candidate})
        self.e.review_domain_change(self.op(), candidate, False, 'Keep the contract as it is', self.rev())
        result = self.update(claim, {'stage': 'lent'})
        self.assertEqual(result['nomination'], {'status': 'not_needed'})
        self.assertFalse([c for c in self.e.discover_evolution('library')['candidates'] if c['status'] == 'nominated'])

    def crew(self):
        clock = lambda: self.tick[0]
        return (Evolution(self.root, writable=True, worker_id='proposer', clock=clock),
                Evolution(self.root, writable=True, worker_id='reviewer', repair_reviewer=True, clock=clock))

    def context(self, engine, work_id):
        attempt = engine.claim_evolution_work(self.op(), work_id)['result']['attempt']
        return json.dumps(engine.get_evolution_work(work_id, attempt)), attempt

    def repair(self, claim, source, value):
        proposer, reviewer = self.crew()
        case = self.e.request_claim_repair(self.op(), claim, 'Fictional doubt', self.rev(), [source])['result']
        _, attempt = self.context(proposer, case['work_id'])
        proposal = proposer.submit_evolution_result(self.op(), case['work_id'], attempt, {
            'action': 'replace', 'reason': 'Fictional reading', 'replacement': {
                'subject': 'Tidal Atlas', 'predicate': 'loan', 'value': value, 'sources': [source]}})['result']
        _, attempt = self.context(reviewer, proposal['next_work_id'])
        reviewer.submit_evolution_result(self.op(), proposal['next_work_id'], attempt, {
            'decision': 'approve', 'reason': 'Fictional check', 'evidence': [source]})
        return case['repair_id']

    def test_repair_work_never_shows_a_withdrawn_update(self):
        claim = self.loan(); source = self.note('Private.')
        self.update(claim, {'stage': 'private-stage'}, source)
        before = self.e.request_claim_repair(self.op(), claim, 'Fictional doubt', self.rev(), [self.source])['result']
        self.withdraw(source)
        self.assertNotIn('private-stage', self.context(self.crew()[0], before['work_id'])[0])
        with self.assertRaisesRegex(ValueError, 'own evidence'):
            self.e.request_claim_repair(self.op(), claim, 'Fictional doubt', self.rev(), [self.source])

    def test_a_contradicted_claim_never_shows_its_withdrawn_update(self):
        claim = self.loan(); source = self.note('Private.')
        self.update(claim, {'stage': 'private-stage'}, source)
        self.agent.enqueue_evolution_work(self.op(), 'claim-reconcile', 'library', [self.source], self.rev(), [claim])
        self.withdraw(source)
        proposer = self.crew()[0]
        work = proposer.list_evolution_work()['eligible'][0]['work_id']
        text, attempt = self.context(proposer, work)
        self.assertNotIn('private-stage', text)

    def test_a_repair_over_an_update_rolls_back_to_it(self):
        claim = self.loan(); ready, wrong = self.note('Ready.'), self.note('Wrong.')
        self.update(claim, {'stage': 'ready'}, ready)
        repair = self.repair(claim, wrong, {**VALUE, 'title': 'Wrong title'})
        self.e.rollback_claim_repair(self.op(), repair, 'The repair was wrong', self.rev())
        self.assertEqual(self.read(claim)['value'], {**VALUE, 'stage': 'ready'})
        shelved = self.note('Now on B2.')
        self.update(claim, {'shelf': 'B2'}, shelved)
        # The rejected repair's source never becomes the claim's base.
        self.assertEqual(self.read(claim)['sources'], [self.source, ready, shelved])
