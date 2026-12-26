"""Field updates and corrections to a saved claim, with approval levels (DR-027, steps 1 and 2). Fictional sources only."""
import copy
import json
import unittest

import test_evolution
from test_evolution import legacy_correction, owner_word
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

    def note(self, words, author='Reader', trust=None):
        self.n += 1
        saved = self.core.capture_input(operation_id=f'note-{self.n}', title='Fictional note', input_type='observation',
            content=words, author=author, captured='2026-12-04', coverage='full', tags=['fixture'],
            expected_revision=self.core.discover()['revision'], **({'trust': trust} if trust else {}))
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

    def test_summary_rows_only_remove_and_keep_counts_conflicts_and_gaps(self):
        claim = self.loan(); self.update(claim, {'stage': 'ready'})
        gone = self.note('Lent to someone else.')
        rival = self.agent.capture_claim(self.op(), 'library', 'Tidal Atlas', 'loan', {**VALUE, 'stage': 'lent'},
                                         [gone], self.rev())['result']['claim_id']
        alone = self.agent.capture_claim(self.op(), 'library', 'Reef Almanac', 'loan', {**VALUE, 'title': 'Reef Almanac'},
                                         [self.source], self.rev())['result']['claim_id']
        self.agent.capture_claim(self.op(), 'library', 'Third Atlas', 'loan', VALUE, [gone], self.rev(),
                                 approval='proposed')

        def same(**asked):
            full = self.agent.query_domain('library', **asked)
            short = self.agent.query_domain('library', detail='summary', **asked)
            for key in set(full) - {'matches', 'provisional', 'history', 'gaps'}:
                self.assertEqual(short[key], full[key], key)  # counts, paging, status and proposals
            for key in ('matches', 'provisional', 'history', 'gaps'):
                self.assertEqual(len(short.get(key, [])), len(full.get(key, [])))
                for row, whole in zip(short.get(key, []), full.get(key, [])):
                    self.assertTrue(all(whole[name] == value for name, value in row.items()))
                    # Whatever a row lacks was null or empty, or is named.
                    self.assertLessEqual({k for k, v in whole.items() if v not in (None, []) and k not in row},
                                         set(short['row_fields_left_out']))
                    self.assertFalse({'sources', 'evidence', 'field_updates', 'support'} & set(row))
            return full, short
        full, short = same()
        self.assertEqual({row['claim_id']: row['reason'] for row in short['provisional']},
                         {claim: 'cardinality_conflict', rival: 'cardinality_conflict'})
        self.assertEqual([row['claim_id'] for row in short['matches']], [alone])
        self.assertEqual(len(short['proposed']), 1)
        same(limit=1); same(limit=1, offset=1); same(query='Reef lent', include_history=True); same(subject='Reef Almanac')
        narrow = self.agent.query_domain('library', detail='summary', value_fields=['stage'])
        self.assertEqual(narrow['matches'][0]['value'], {'stage': 'requested'})
        self.assertEqual(narrow['value_fields_left_out'], ['checked_on', 'shelf', 'title'])
        self.assertEqual(narrow['provisional'], short['provisional'])  # a dispute shows whole values
        self.assertEqual(self.agent.query_domain('library', query=alone)['matches'][0]['sources'], [self.source])
        # A withdrawn source: the claim stays a gap, with nothing it said.
        self.withdraw(gone)
        _, short = same()
        self.assertEqual([row['claim_id'] for row in short['gaps']], [rival])
        self.assertTrue(short['gaps'][0]['affected_by_withdrawal'])
        self.assertNotIn('lent', json.dumps(short).casefold())
        for wrong in ({'detail': 'short'}, {'value_fields': ['stage']}, {'detail': 'summary', 'value_fields': []},
                      {'detail': 'summary', 'evidence_format': 'compact_v1'}):
            with self.subTest(wrong), self.assertRaises(ValueError):
                self.agent.query_domain('library', **wrong)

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

    def owner(self, words='Fixture agent: Is the shelf Mine? Fictional owner: Yes.'):
        if not hasattr(self, 'person'):
            approval = owner_word(self.core, words)
            self.person = approval['approved_by']
            return approval
        return owner_word(self.core, words, self.person)

    def correct(self, claim, value, engine=None, **approval):
        approval = approval or self.owner()
        return (engine or self.agent).correct_claim(self.op(), claim, value, 'The user picked the shelf', self.rev(),
                                                    **approval)['result']

    def approve(self, claim, changes, engine=None, approval=None, source=None):
        return self.update(claim, changes, source, engine, approval='explicit', **(approval or self.owner()))

    def legacy(self, claim):
        legacy_correction(self.e, self.op(), claim, {**VALUE, 'shelf': 'Mine'}, 'Shelf')

    def test_new_claims_and_updates_are_the_agents_own(self):
        claim = self.loan()
        self.assertEqual((self.read(claim)['approval'], self.row(claim)['versions'][0]['approval']), ('none', 'none'))
        self.assertEqual(self.update(claim, {'stage': 'ready'})['approval'], 'none')
        current = self.read(claim)
        self.assertEqual((current['approval'], current['authority'], current['protected']),
                         ('none', 'provisional_claim', False))
        self.assertNotIn('approved_by', current)
        self.assertEqual(current['field_updates']['stage']['approval'], 'none')

    def test_correction_cites_the_users_words_and_keeps_sources_and_authors(self):
        claim = self.loan(); self.update(claim, {'stage': 'ready'}, ready := self.note('Ready.', author='Library desk'))
        before = self.read(claim); approval = self.owner()
        result = self.correct(claim, {**VALUE, 'stage': 'ready', 'shelf': 'Mine'}, **approval)
        self.assertEqual((result['version'], result['changed_fields'], result['approval']), (3, ['shelf'], 'explicit'))
        current = self.read(claim); words = approval['approval_sources'][0]
        self.assertEqual(current['value']['shelf'], 'Mine')
        self.assertEqual(current['sources'], [self.source, ready, words])
        self.assertEqual(current['original_authors'], ['Fictional owner', 'Fixture source', 'Library desk'])
        self.assertEqual((current['approval'], current['approved_by'], current['approval_sources']),
                         ('explicit', approval['approved_by'], [words]))
        # Who wrote it is still the agent's connection; the claim is not relabelled as the user's report.
        self.assertEqual((current['origin'], current['contributor'], current['capture_method']),
                         (before['origin'], 'local-client', 'correction'))
        self.assertEqual((current['authority'], current['protected']), ('owner_approved', True))
        # The user stated the whole value, so their words back every field; earlier sources stay listed.
        self.assertEqual({f: u['approval'] for f, u in current['field_updates'].items()},
                         dict.fromkeys(VALUE, 'explicit'))
        self.assertEqual([e['source_id'] for e in current['evidence']], [words['source_id']])
        self.assertNotIn('basis', current)

    def test_approving_one_field_covers_only_that_field(self):
        claim = self.loan(); approval = self.owner()
        self.approve(claim, {'stage': 'ready'}, approval=approval, source=approval['approval_sources'][0])
        current = self.read(claim)
        self.assertEqual({f: u['approval'] for f, u in current['field_updates'].items()}, {'stage': 'explicit'})
        # The other fields still rest on the claim's first source.
        self.assertIn(self.source['source_id'], [e['source_id'] for e in current['evidence']])

    def test_an_agents_own_change_to_an_approved_claim_is_refused_with_what_to_cite(self):
        claim = self.loan(); self.correct(claim, {**VALUE, 'shelf': 'Mine'})
        before = self.row(claim)
        with self.assertRaisesRegex(PermissionError, 'approval_sources'):
            self.update(claim, {'stage': 'ready'})
        self.assertEqual(self.row(claim), before)

    def test_an_approved_claim_changes_at_write_access_with_the_users_word(self):
        claim = self.loan(); first = self.owner(); self.correct(claim, {**VALUE, 'shelf': 'Mine'}, **first)
        second = self.owner('Fixture agent: It came in, mark it ready? Fictional owner: Yes.')
        result = self.approve(claim, {'stage': 'ready'}, approval=second)
        self.assertEqual((result['version'], result['approval']), (3, 'explicit'))
        current = self.read(claim)
        self.assertEqual(current['value'], {**VALUE, 'shelf': 'Mine', 'stage': 'ready'})
        self.assertEqual(current['approval_sources'], first['approval_sources'] + second['approval_sources'])
        # A later correction states the whole value, so only its words support the claim from then on.
        third = self.owner('Fixture agent: Back to A1? Fictional owner: Yes.')
        self.correct(claim, {**VALUE, 'stage': 'ready'}, **third)
        self.assertEqual(self.read(claim)['approval_sources'], third['approval_sources'])

    def test_an_agents_own_claim_takes_the_users_word_for_one_field(self):
        claim = self.loan()
        self.approve(claim, {'stage': 'ready'})
        current = self.read(claim)
        self.assertEqual((current['approval'], current['field_updates']['stage']['approval']), ('explicit', 'explicit'))

    def test_explicit_approval_without_valid_evidence_is_refused(self):
        claim = self.loan(); self.correct(claim, {**VALUE, 'shelf': 'Mine'}); before = self.row(claim)
        good = self.owner(); gone = self.owner(); self.withdraw(gone['approval_sources'][0])
        link = self.core.capture_input(operation_id='fixture-link', title='Fictional link', input_type='observation',
            content='https://example.invalid/shelf', author='Fictional owner', captured=None, coverage='reference',
            tags=['fixture'], expected_revision=self.core.discover()['revision'])
        record = self.core.capture_observation(operation_id='fixture-note', domain='library', subject='Tidal Atlas',
            text='The owner wants it on the Mine shelf.', sources=[self.source['source_id']],
            expected_revision=self.core.discover()['revision'])['result']
        cite = lambda source_id, revision: [{'source_id': source_id, 'revision': revision, 'locator': 'line 1'}]
        cases = {
            'no evidence': dict(approved_by=good['approved_by']),
            'no person': dict(approval_sources=good['approval_sources']),
            'the user as text': dict(good, approved_by='the user'),
            'unknown person': dict(good, approved_by='ent-' + '0' * 16),
            'withdrawn words': gone,
            'a link alone': dict(good, approval_sources=cite(link['result']['source_id'], link['revision'])),
            'a record, not words': dict(good, approval_sources=cite(record['source_id'], self.core.discover()['revision'])),
        }
        for label, approval in cases.items():
            with self.subTest(label), self.assertRaises(ValueError):
                self.approve(claim, {'stage': 'ready'}, approval=approval)
        for level in ('proposed', 'standing'):
            with self.subTest(level), self.assertRaisesRegex(ValueError, 'explicit'):
                self.update(claim, {'stage': 'ready'}, approval=level, **good)
        with self.assertRaises(ValueError):
            self.update(claim, {'stage': 'ready'}, approval='none', **good)
        with self.assertRaisesRegex(ValueError, 'approval_sources'):
            self.agent.correct_claim(self.op(), claim, {**VALUE, 'stage': 'ready'}, 'No word', self.rev())
        self.assertEqual(self.row(claim), before)

    def test_a_correction_saved_before_approval_levels_reads_as_explicit(self):
        claim = self.loan(); self.legacy(claim)
        current = self.read(claim)
        self.assertNotIn('approval', self.row(claim)['versions'][-1])
        self.assertEqual((current['approval'], current['authority']), ('explicit', 'owner_approved'))
        with self.assertRaisesRegex(PermissionError, 'approval_sources'):
            self.update(claim, {'stage': 'ready'})
        with self.assertRaisesRegex(ValueError, 'approved'):
            self.e.request_claim_repair(self.op(), claim, 'Fictional doubt', self.rev(), [self.source])
        approval = self.owner()
        self.approve(claim, {'stage': 'ready'}, approval=approval)
        current = self.read(claim)
        self.assertEqual(current['value'], {**VALUE, 'shelf': 'Mine', 'stage': 'ready'})
        self.assertEqual((current['approval'], current['approval_sources']), ('explicit', approval['approval_sources']))
        self.assertEqual(current['origin'], 'human_reported')  # kept from the older correction, not rewritten
        self.assertNotIn('basis', current)

    def test_automated_work_cannot_change_or_outrank_an_approved_claim(self):
        claim = self.loan(); self.correct(claim, {**VALUE, 'shelf': 'Mine'})
        with self.assertRaisesRegex(ValueError, 'approved'):
            self.e.request_claim_repair(self.op(), claim, 'Fictional doubt', self.rev(), [self.source])
        # A contradicting reconciliation queues no repair for it.
        self.agent.enqueue_evolution_work(self.op(), 'claim-reconcile', 'library', [self.source], self.rev(), [claim])
        proposer = self.crew()[0]
        work = next(w['work_id'] for w in proposer.list_evolution_work()['eligible'] if w['type'] == 'claim-reconcile')
        _, attempt = self.context(proposer, work)
        result = proposer.submit_evolution_result(self.op(), work, attempt, {'claim_ids': [claim],
            'disposition': 'contradicted', 'rationale': 'Fictional contradiction'})['result']
        self.assertEqual(result['repairs'], [])
        # An agent's own claim that disagrees does not outrank the approved one.
        other = self.agent.capture_claim(self.op(), 'library', 'Tidal Atlas', 'loan', {**VALUE, 'shelf': 'B9'},
                                         [self.source], self.rev())['result']['claim_id']
        view = self.view()
        self.assertEqual([c['claim_id'] for c in view['matches']], [claim])
        self.assertEqual([(c['claim_id'], c['reason']) for c in view['provisional']], [(other, 'cardinality_conflict')])

    def test_unattended_and_worker_connections_cannot_record_explicit_approval(self):
        claim = self.loan(); approval = self.owner(); before = self.row(claim)
        unattended = Evolution(self.root, writable=True, unattended=True)
        for label, call in (
                ('unattended update', lambda: self.approve(claim, {'stage': 'ready'}, unattended, approval)),
                ('unattended correction', lambda: self.correct(claim, {**VALUE, 'shelf': 'Mine'}, unattended, **approval)),
                ('worker correction', lambda: self.correct(claim, {**VALUE, 'shelf': 'Mine'}, self.w, **approval))):
            with self.subTest(label), self.assertRaises(PermissionError):
                call()
        self.assertEqual(self.row(claim), before)
        # The unattended profile still saves its own changes.
        self.assertEqual(self.update(claim, {'stage': 'ready'}, engine=unattended)['approval'], 'none')

    def test_withdrawing_the_users_words_hides_the_claim_like_a_withdrawn_source(self):
        claim = self.loan(); approval = self.owner(); self.correct(claim, {**VALUE, 'shelf': 'Mine'}, **approval)
        self.withdraw(approval['approval_sources'][0])
        view = self.view()
        self.assertEqual(view['matches'] + view['provisional'], [])
        self.assertEqual([g['claim_id'] for g in view['gaps']], [claim])
        with self.assertRaisesRegex(ValueError, 'own source'):
            self.approve(claim, {'stage': 'ready'})

    def test_a_correction_rests_on_the_users_words_alone(self):
        claim = self.loan(); self.withdraw(self.source)
        self.correct(claim, {**VALUE, 'shelf': 'Mine'})
        current = self.read(claim)
        self.assertEqual((current['approval'], current['value']['shelf']), ('explicit', 'Mine'))
        self.assertIn(self.source, current['sources'])  # listed as history
        self.assertNotIn(self.source['source_id'], [e['source_id'] for e in current['evidence']])

    def test_a_claim_citing_sixteen_sources_can_still_be_corrected(self):
        claim = self.loan(boot=False)
        for index in range(15):
            self.update(claim, {f'mark_{index}': 'seen'})
        approval = self.owner()
        self.correct(claim, {**VALUE, 'shelf': 'Mine'}, **approval)
        current = self.read(claim)
        self.assertEqual(len(current['sources']), 16)
        self.assertEqual(current['sources'][-1], approval['approval_sources'][0])
        self.assertNotIn(self.source, current['sources'])  # the oldest gave way; version 1 still cites it
        self.assertEqual(self.row(claim)['versions'][0]['sources'], [self.source])

    def test_correction_replays_and_may_leave_the_contract(self):
        claim = self.loan(); approval = self.owner(); rev = self.rev()
        args = ('same-fix', claim, 'shelved', 'The user says it is just shelved', rev)
        first = self.agent.correct_claim(*args, **approval)
        self.assertEqual(self.agent.correct_claim(*args, **approval), first)
        self.assertEqual(first['result']['changed_fields'], ['*'])
        self.assertEqual(self.read(claim)['reason'], 'value_type')
        self.assertEqual(first['result']['nomination']['status'], 'nominated')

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


STATUS = {'predicates': {
    'status': {'value_type': 'string', 'cardinality': 'one', 'temporal': True},
    'genre': {'value_type': 'string', 'cardinality': 'many', 'temporal': True},
    'shelf': {'value_type': 'string', 'cardinality': 'one', 'temporal': False}}}


class DatedClaimTests(unittest.TestCase):
    """A later-dated claim closes an earlier open-ended one for a temporal predicate (DR-027, step 3)."""
    rev, op, process = ClaimUpdateTests.rev, ClaimUpdateTests.op, ClaimUpdateTests.process
    note, withdraw, owner, crew, context = (getattr(ClaimUpdateTests, name) for name in
                                            ('note', 'withdraw', 'owner', 'crew', 'context'))

    def setUp(self):
        ClaimUpdateTests.setUp(self)
        self.e.bootstrap_domain(self.op(), 'library', STATUS, 'Reviewed fictional contract', self.rev())

    def dated(self, value, start, end=None, predicate='status', source=None, engine=None, **approval):
        if approval:
            approval['approval'] = 'explicit'
        return (engine or self.agent).capture_claim(self.op(), 'library', 'Tidal Atlas', predicate, value,
            [source or self.source], self.rev(), effective_from=start, effective_to=end, **approval)['result']['claim_id']

    def view(self, **kwargs):
        return self.agent.query_domain('library', **kwargs)

    def ids(self, rows):
        return sorted(row['claim_id'] for row in rows)

    def closes(self, view):
        return {row['claim_id']: (row['closed_on'], row['closed_by']) for row in view['history']}

    def assert_current(self, current, history=(), provisional=()):
        view = self.view(include_history=True)
        self.assertEqual(self.ids(view['matches']), sorted(current))
        self.assertEqual(self.ids(view['history']), sorted(history))
        self.assertEqual(self.ids(view['provisional']), sorted(provisional))
        return view

    def test_a_later_dated_claim_closes_an_open_earlier_one(self):
        requested = self.dated('requested', '2026-01-05'); ready = self.dated('ready', '2026-02-01')
        view = self.view()
        self.assertEqual(self.ids(view['matches']), [ready])
        self.assertEqual((view['provisional'], view['total_counts']['history']), ([], 1))
        self.assertNotIn('history', view)
        history = self.assert_current([ready], [requested])
        earlier = history['history'][0]
        self.assertEqual((earlier['closed_on'], earlier['closed_by'], earlier['effective_to']),
                         ('2026-02-01', ready, None))
        self.assertNotIn('closed_by', history['matches'][0])
        # What it was on a given day.
        for day, expected in (('2025-12-31', []), ('2026-01-05', [requested]), ('2026-01-31', [requested]),
                              ('2026-02-01', [ready]), ('2027-06-01', [ready])):
            with self.subTest(day):
                self.assertEqual(self.ids(self.view(at=day)['matches']), expected)
        # Nothing is stored on the earlier claim: the close is worked out when read.
        self.assertEqual(len(self.e.store.read()[1]['claims'][requested]['versions']), 1)

    def test_three_claims_close_in_order_whatever_order_they_were_saved_in(self):
        lent = self.dated('lent', '2026-03-01')
        requested = self.dated('requested', '2026-01-05')
        ready = self.dated('ready', '2026-02-01')
        view = self.assert_current([lent], [requested, ready])
        self.assertEqual(self.closes(view), {requested: ('2026-02-01', ready), ready: ('2026-03-01', lent)})
        self.assertEqual(self.ids(self.view(at='2026-02-14')['matches']), [ready])

    def test_real_conflicts_stay_conflicts(self):
        cases = {
            'same start date, different values': (('requested', '2026-01-05', None), ('ready', '2026-01-05', None)),
            'earlier end date runs past the later start': (('requested', '2026-01-05', '2026-02-15'),
                                                            ('ready', '2026-02-01', None)),
            'undated beside dated': (('requested', None, None), ('ready', '2026-02-01', None)),
        }
        for label, claims in cases.items():
            with self.subTest(label):
                self.setUp()
                ids = [self.dated(*claim) for claim in claims]
                view = self.assert_current([], [], ids)
                self.assertEqual({row['reason'] for row in view['provisional']}, {'cardinality_conflict'})

    def test_an_earlier_claim_ended_before_the_later_start_is_neither_closed_nor_in_conflict(self):
        requested = self.dated('requested', '2026-01-05', '2026-01-20'); ready = self.dated('ready', '2026-02-01')
        view = self.assert_current([requested, ready])
        self.assertNotIn('closed_by', next(row for row in view['matches'] if row['claim_id'] == requested))

    def test_predicates_with_many_values_and_non_temporal_predicates_are_unchanged(self):
        poetry = self.dated('poetry', '2026-01-05', predicate='genre')
        maps = self.dated('maps', '2026-02-01', predicate='genre')
        shelf = self.dated('A1', '2026-01-05', predicate='shelf')
        view = self.assert_current([poetry, maps], [], [shelf])
        self.assertEqual(view['provisional'][0]['reason'], 'temporal_value')

    def test_an_agents_later_claim_closes_one_the_user_approved(self):
        requested = self.dated('requested', '2026-01-05', **self.owner())
        ready = self.dated('ready', '2026-02-01')
        view = self.assert_current([ready], [requested])
        self.assertEqual((view['history'][0]['approval'], view['history'][0]['authority']), ('explicit', 'owner_approved'))
        self.assertEqual(self.ids(self.view(at='2026-01-10')['matches']), [requested])

    def test_an_agents_claim_cannot_contradict_the_approved_dates(self):
        approved = self.dated('requested', '2026-01-05', '2026-03-31', **self.owner())
        for label, start in (('same start date', '2026-01-05'), ('inside the approved range', '2026-02-01')):
            with self.subTest(label), self.assertRaisesRegex(PermissionError, 'later effective_from') as refused:
                self.dated('ready', start)
            self.assertIn(approved, str(refused.exception))
        self.assert_current([approved])
        # The same value agrees with the approval, and a later date follows it.
        self.dated('requested', '2026-01-05')
        after = self.dated('ready', '2026-04-01')
        self.assertIn(after, self.ids(self.view()['matches']))

    def test_an_owner_approved_claim_closes_or_outranks_anything_earlier(self):
        agents = self.dated('requested', '2026-01-05')
        owners = self.dated('ready', '2026-01-05', **self.owner())
        view = self.assert_current([owners], [], [agents])
        self.assertEqual(view['provisional'][0]['reason'], 'cardinality_conflict')
        later = self.dated('lent', '2026-02-01', **self.owner())
        view = self.assert_current([later], [owners], [agents])
        self.assertEqual(self.closes(view), {owners: ('2026-02-01', later)})

    def test_withdrawing_the_later_claim_reopens_the_earlier_one(self):
        requested = self.dated('requested', '2026-01-05')
        source = self.note('Ready on 1 February.')
        ready = self.dated('ready', '2026-02-01', source=source)
        self.assert_current([ready], [requested])
        self.withdraw(source)
        view = self.assert_current([requested])
        current = view['matches'][0]
        self.assertEqual(current['effective_to'], None)
        self.assertFalse({'closed_on', 'closed_by'} & set(current))
        self.assertEqual([gap['claim_id'] for gap in view['gaps']], [ready])

    def test_update_with_a_later_as_of_points_to_a_new_dated_claim(self):
        requested = self.dated('requested', '2026-01-05')
        with self.assertRaisesRegex(ValueError, "effective_from='2026-02-01'"):
            self.agent.update_claim(self.op(), requested, [self.note('Ready.')], 'Moved on', self.rev(),
                                    value='ready', as_of='2026-02-01')
        # Fixing what it said for its own dates is still an update.
        self.agent.update_claim(self.op(), requested, [self.note('It was reserved.')], 'Misread', self.rev(),
                                value='reserved', as_of='2026-01-05')
        self.agent.update_claim(self.op(), requested, [self.note('It was on hold.')], 'Misread', self.rev(),
                                value='on hold')
        self.assertEqual(self.view()['matches'][0]['value'], 'on hold')

    def test_a_worker_follows_the_same_rule_and_is_held_not_refused(self):
        approved = self.dated('requested', '2026-01-05', **self.owner())
        work = self.agent.enqueue_evolution_work(self.op(), 'claim-extract', 'library', [self.source],
                                                 self.rev())['result']['work_id']
        attempt = self.w.claim_evolution_work(self.op(), work)['result']['attempt']
        claim = {'subject': 'Tidal Atlas', 'predicate': 'status', 'sources': [self.source]}
        same, later = self.w.submit_evolution_result(self.op(), work, attempt, {'claims': [
            {**claim, 'value': 'ready', 'effective_from': '2026-01-05'},
            {**claim, 'value': 'lent', 'effective_from': '2026-03-01'}]})['result']['claim_ids']
        view = self.assert_current([later], [approved], [same])
        self.assertEqual(self.closes(view), {approved: ('2026-03-01', later)})

    def test_a_repair_and_its_rollback_move_the_close_with_them(self):
        requested = self.dated('requested', '2026-01-05')
        undated = self.dated('ready', None)
        self.assert_current([], [], [requested, undated])
        proposer, reviewer = self.crew()
        case = self.e.request_claim_repair(self.op(), undated, 'Missing date', self.rev(), [self.source])['result']
        _, attempt = self.context(proposer, case['work_id'])
        replacement = {'subject': 'Tidal Atlas', 'predicate': 'status', 'value': 'ready', 'sources': [self.source],
                       'effective_from': '2026-02-01'}
        proposal = proposer.submit_evolution_result(self.op(), case['work_id'], attempt, {
            'action': 'replace', 'reason': 'Fictional reading', 'replacement': replacement})['result']
        _, attempt = self.context(reviewer, proposal['next_work_id'])
        reviewer.submit_evolution_result(self.op(), proposal['next_work_id'], attempt, {
            'decision': 'approve', 'reason': 'Fictional check', 'evidence': [self.source]})
        self.assert_current([undated], [requested])
        self.e.rollback_claim_repair(self.op(), case['repair_id'], 'The date was wrong', self.rev())
        view = self.assert_current([], [], [requested, undated])
        self.assertFalse(any('closed_by' in row for row in view['provisional']))
        # A claim the user approved gets no repair, closed or not.
        approved = self.dated('lent', '2026-03-01', **self.owner())
        with self.assertRaisesRegex(ValueError, 'approved'):
            self.e.request_claim_repair(self.op(), approved, 'Fictional doubt', self.rev(), [self.source])

    def test_history_pages_like_the_other_lists_and_survives_compact_evidence(self):
        days = ['2026-01-05', '2026-02-01', '2026-03-01', '2026-04-01']
        ids = [self.dated(f'stage {n}', day) for n, day in enumerate(days)]
        first = self.view(include_history=True, limit=2)
        self.assertEqual((len(first['history']), first['total_counts']['history'], first['next_offset']), (2, 3, 2))
        second = self.view(include_history=True, limit=2, offset=2)
        self.assertEqual(self.ids(first['history'] + second['history']), sorted(ids[:3]))
        compact = self.view(include_history=True, evidence_format='compact_v1')
        self.assertIn('_metadata_ref', compact['history'][0]['evidence'][0])
        with self.assertRaises(ValueError):
            self.view(include_history='yes')
