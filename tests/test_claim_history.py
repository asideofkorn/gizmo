"""Reading a claim's versions, relabelling older corrections, retiring and splitting claims (DR-027, step 5).
Fictional data only."""
import copy
import json
import unittest

import test_claim_updates
import test_standing_approval
from test_claim_updates import LOAN, VALUE
from evolution import Evolution

STRING = {'value_type': 'string', 'cardinality': 'one', 'temporal': False}
SPLIT = {'predicates': {**LOAN['predicates'], 'stage': {**STRING, 'temporal': True},
    'place': {'value_type': 'object', 'cardinality': 'one', 'temporal': False,
              'fields': {'title': 'string', 'shelf': 'string', 'checked_on': {'type': 'string', 'nullable': True}},
              'required': ['title']}}}
PARTS = [{'predicate': 'place', 'fields': ['title', 'shelf', 'checked_on']}, {'predicate': 'stage', 'fields': ['stage']}]


class Fixture(test_standing_approval.Fixture):
    legacy = test_claim_updates.ClaimUpdateTests.legacy

    def shelve(self):
        self.e.bootstrap_domain(self.op(), 'library', SPLIT, 'Reviewed fictional contract', self.rev())
        return self.loan(boot=False)

    def corrected(self):
        """Saved from one source, moved on with another, then corrected by the owner before approval levels."""
        claim = self.shelve(); self.ready = self.notice()
        self.update(claim, {'stage': 'ready'}, self.ready)
        test_claim_updates.legacy_correction(self.e, self.op(), claim, {**VALUE, 'stage': 'ready', 'shelf': 'Mine'}, 'Shelf')
        return claim

    def history(self, claim, engine=None, **page):
        return (engine or Evolution(self.root)).get_claim_history(claim, **page)

    def relabel(self, *claims, engine=None, approval=None, **own):
        return (engine or self.agent).relabel_claims(self.op(), [{'claim_id': claim, **own} for claim in claims],
            'Restore what the correction dropped', expected_revision=self.rev(), **(approval or self.owner()))['result']

    def retire(self, *claims, engine=None, approval=None):
        return (engine or self.agent).retire_claims(self.op(), list(claims), 'Its facts moved', self.rev(),
            **({'approval': 'explicit', **approval} if approval else {}))['result']

    def undo(self, change, engine=None, approval=None, claim_ids=None):
        return (engine or self.agent).undo_claim_change(self.op(), change['change_id'], 'Put it back', self.rev(),
            claim_ids=claim_ids, **({'approval': 'explicit', **approval} if approval else {}))['result']

    def matched(self):
        return {c['claim_id'] for c in self.view()['matches']}


class ClaimHistoryTests(Fixture, unittest.TestCase):
    def test_history_shows_what_a_correction_replaced(self):
        claim = self.corrected(); seen = self.history(claim)
        self.assertEqual([v['version'] for v in seen['versions']], [1, 2, 3])
        self.assertEqual([v['value']['shelf'] for v in seen['versions']], ['A1', 'A1', 'Mine'])
        self.assertEqual([v['approval'] for v in seen['versions']], ['none', 'none', 'explicit'])
        self.assertEqual((seen['versions'][2]['approval_evidence'], seen['needs_relabel']), ('not_recorded', True))
        self.assertEqual({f: (e['version'], e['approval']) for f, e in seen['fields'].items()},
                         {'title': (1, 'none'), 'checked_on': (1, 'none'), 'stage': (2, 'none'), 'shelf': (3, 'explicit')})
        self.assertEqual(seen['fields']['stage']['sources'], [self.ready])
        page = self.history(claim, limit=1, offset=1)
        self.assertEqual(([v['version'] for v in page['versions']], page['total_versions'], page['next_offset']), ([2], 3, 2))
        self.rejected(ValueError, 'Unknown claim', lambda: self.history('cl-' + '0' * 24))
        self.rejected(ValueError, 'limit', lambda: self.history(claim, limit=0))

    def test_history_withholds_versions_that_rest_on_a_withdrawn_source(self):
        claim = self.loan(); source = self.note('The private stage.')
        self.update(claim, {'stage': 'private-stage'}, source); self.update(claim, {'stage': 'lent'})
        self.assertIn('private-stage', json.dumps(self.history(claim)))
        self.withdraw(source); seen = self.history(claim)
        self.assertNotIn('private-stage', json.dumps(seen))
        self.assertEqual([v['status'] for v in seen['versions']], ['available', 'source_unavailable', 'available'])
        self.assertTrue(seen['versions'][1]['details_withheld'])

    def test_an_older_correction_does_not_reveal_a_withdrawn_source_through_history(self):
        claim = self.loan(); source = self.note('The private stage.'); self.update(claim, {'stage': 'private-stage'}, source)
        test_claim_updates.legacy_correction(self.e, self.op(), claim, {**VALUE, 'stage': 'private-stage', 'shelf': 'Mine'}, 'Shelf')
        self.withdraw(source)
        seen = self.history(claim)
        self.assertNotIn('private-stage', json.dumps(seen)); self.assertNotIn('fields', seen); self.assertNotIn('subject', seen)
        self.assertEqual([v['status'] for v in seen['versions']], ['available', 'source_unavailable', 'source_unavailable'])
        # Relabelling would tie the claim to that source and hide it, so it is refused instead.
        self.rejected(ValueError, 'withdrawn', lambda: self.relabel(claim))


class RelabelTests(Fixture, unittest.TestCase):
    def test_relabelling_restores_sources_authors_and_approval_by_field(self):
        claim = self.corrected(); before = copy.deepcopy(self.row(claim)['versions']); approval = self.owner()
        words = approval['approval_sources'][0]
        result = self.relabel(claim, approval=approval)
        self.assertEqual(result['claims'], [{'claim_id': claim, 'version': 4, 'approval': 'explicit', 'fields': {
            'title': 'none', 'checked_on': 'none', 'stage': 'none', 'shelf': 'explicit'}}])
        current = self.read(claim)
        self.assertEqual(current['value'], {**VALUE, 'stage': 'ready', 'shelf': 'Mine'})
        self.assertEqual(current['sources'], [self.source, self.ready, words])
        self.assertEqual(current['original_authors'], ['Fictional owner', 'Fixture source', 'Library desk'])
        self.assertEqual((current['origin'], current['contributor'], current['capture_method']),
                         ('agent_derived', 'local-client', 'relabel'))
        self.assertEqual((current['approval'], current['approved_by'], current['approval_sources']),
                         ('explicit', approval['approved_by'], [words]))
        self.assertEqual(current['field_updates']['shelf']['approval_sources'], [words])
        self.assertEqual(self.row(claim)['versions'][:3], before)
        self.assertFalse(self.history(claim)['needs_relabel'])
        # Still the owner's: an agent's own change is refused, on any field.
        self.rejected(PermissionError, 'only with their word', lambda: self.update(claim, {'stage': 'lent'}, self.source))
        # The restored sources support the claim again.
        self.withdraw(self.ready)
        self.assertEqual(self.view()['matches'], [])

    def test_each_claim_may_cite_the_words_behind_its_own_correction(self):
        claim, other = self.corrected(), self.loan(boot=False, value={**VALUE, 'title': 'Other'})
        test_claim_updates.legacy_correction(self.e, self.op(), other, {**VALUE, 'title': 'Other', 'shelf': 'B2'}, 'Shelf')
        original = self.owner('Fictional owner: the shelf is Mine.'); approval = self.owner()
        self.agent.relabel_claims(self.op(), [{'claim_id': claim, 'approval_sources': original['approval_sources']},
                                              {'claim_id': other}], 'Restore both', expected_revision=self.rev(), **approval)
        rows = self.e.store.read()[1]['claims']
        self.assertEqual([rows[c]['versions'][-1]['approval_sources'] for c in (claim, other)],
                         [original['approval_sources'], approval['approval_sources']])

    def test_an_approval_locator_that_is_not_a_line_range_says_how_to_cite_the_words(self):
        claim = self.corrected(); approval = self.owner()
        for locator in ('entire input', 'lines 3-1'):
            cited = {**approval, 'approval_sources': [{**approval['approval_sources'][0], 'locator': locator}]}
            self.rejected(ValueError, r"approval_sources locator.*'line N' or 'lines N-M'.*capture_input returned",
                          lambda: self.relabel(claim, approval=cited))

    def test_a_later_update_and_a_second_correction_are_worked_through(self):
        claim = self.corrected(); self.legacy(claim)  # changes the stage back to requested
        self.approve(claim, {'checked_on': '2026-12-06'})
        self.assertTrue(self.history(claim)['needs_relabel'])
        fields = self.relabel(claim)['claims'][0]['fields']
        self.assertEqual(fields, {'title': 'none', 'shelf': 'explicit', 'stage': 'explicit', 'checked_on': 'explicit'})
        self.assertEqual(self.read(claim)['origin'], 'agent_derived')

    def test_a_correction_that_changed_nothing_returns_to_the_agents_own(self):
        claim = self.loan(); test_claim_updates.legacy_correction(self.e, self.op(), claim, VALUE, 'Same')
        self.assertEqual(self.relabel(claim)['claims'][0]['approval'], 'none')
        current = self.read(claim)
        self.assertEqual((current['approval'], current['protected'], current['sources']), ('none', False, [self.source]))
        self.assertNotIn('approved_by', current)
        self.assertEqual(self.update(claim, {'stage': 'ready'})['approval'], 'none')

    def test_relabelling_needs_the_present_users_word_and_an_older_correction(self):
        claim = self.corrected(); words = self.owner(); plain = self.loan(boot=False, value={**VALUE, 'title': 'Plain'})
        for engine in (self.scheduled, self.w, Evolution(self.root)):
            self.rejected(PermissionError, '', lambda: self.relabel(claim, engine=engine, approval=words))
        gone = self.owner(); self.withdraw(gone['approval_sources'][0])
        record = {**words, 'approval_sources': [{**self.source, 'source_id': 'fictional-record'}]}
        for bad in (gone, record, {**words, 'approved_by': 'the user'}, {**words, 'approval_sources': []}):
            self.rejected(ValueError, '', lambda: self.relabel(claim, approval=bad))
        # The words given for one claim are checked the same way.
        for bad in (gone, record):
            self.rejected(ValueError, '', lambda: self.relabel(claim, approval=words, approval_sources=bad['approval_sources']))
        # One claim that doesn't qualify leaves the whole set as it was.
        self.rejected(ValueError, 'nothing to relabel', lambda: self.relabel(claim, plain, approval=words))
        self.rejected(ValueError, 'twice', lambda: self.relabel(claim, claim, approval=words))
        self.rejected(ValueError, 'claims lists', lambda: self.relabel(claim, approval=words, approval_level='none'))

    def test_undoing_a_relabel_restores_the_correction_and_it_can_be_done_again(self):
        claim = self.corrected(); before = self.row(claim)['versions'][-1]; change = self.relabel(claim)
        self.rejected(PermissionError, 'their word', lambda: self.undo(change))
        words = self.owner()
        self.rejected(PermissionError, 'user present', lambda: self.undo(change, self.scheduled, words))
        self.undo(change, approval=words)
        now = self.row(claim)['versions'][-1]
        # The undo is a write of its own, so it records its own writer, not the restored version's.
        self.assertEqual({k: v for k, v in now.items() if k in before and k not in ('version', 'capture_method', 'recorded_at', 'writer')},
                         {k: v for k, v in before.items() if k not in ('version', 'capture_method', 'recorded_at', 'writer')})
        self.assertEqual((now['version'], self.read(claim)['approval']), (5, 'explicit'))
        self.rejected(ValueError, 'already undone', lambda: self.undo(change, approval=words))
        self.withdraw(change_words := self.history(claim)['changes'][0]['approval_sources'][0])
        self.assertEqual(self.relabel(claim, approval=words)['claims'][0]['fields']['shelf'], 'explicit')
        self.assertNotIn(change_words, self.read(claim)['approval_sources'])
        self.assertEqual([c['action'] for c in self.history(claim)['changes']], ['relabel', 'undo', 'relabel'])

    def test_a_later_change_blocks_undo(self):
        claim = self.corrected(); change = self.relabel(claim); self.approve(claim, {'stage': 'lent'})
        words = self.owner()
        self.rejected(ValueError, 'changed again', lambda: self.undo(change, approval=words))


class RetireTests(Fixture, unittest.TestCase):
    def duplicate(self):
        first = self.shelve(); second = self.loan(boot=False, value={**VALUE, 'shelf': 'B9'})
        self.assertEqual({c['reason'] for c in self.view()['provisional']}, {'cardinality_conflict'})
        return first, second

    def test_a_retired_duplicate_stops_conflicting_and_stays_readable(self):
        kept, extra = self.duplicate(); before = copy.deepcopy(self.row(extra)['versions'])
        change = self.retire({'claim_id': extra, 'replaced_by': [kept]})
        view = self.agent.query_domain('library', include_history=True)
        self.assertEqual(([c['claim_id'] for c in view['matches']], view['provisional'], view['gaps']), ([kept], [], []))
        self.assertEqual([(c['claim_id'], c['retired']['replaced_by']) for c in view['history']], [(extra, [kept])])
        self.assertEqual(self.view()['total_counts']['history'], 1)
        self.assertNotIn(extra, [c['claim_id'] for c in self.agent.query_domain('library', at='2026-12-01')['matches']])
        state = self.e.store.read()[1]
        self.assertNotIn(extra, state['claims'])  # an older release cannot take it as in force
        self.assertEqual(state['retired_claims'][extra]['versions'], before)
        seen = self.history(extra)
        self.assertEqual((seen['status'], seen['changes'][0]['reason'], len(seen['versions'])), ('retired', 'Its facts moved', 1))
        for change_it in (lambda: self.update(extra, {'stage': 'lent'}, self.source),
                          lambda: self.retire({'claim_id': extra})):
            self.rejected(ValueError, 'retired', change_it)
        self.undo(change)
        self.assertEqual({c['claim_id'] for c in self.view()['provisional']}, {kept, extra})
        self.assertEqual(self.row(extra)['versions'], before)
        self.assertNotIn('retired', self.row(extra))

    def test_a_split_copies_values_sources_and_approval_by_field(self):
        claim = self.corrected(); approval = self.owner()
        self.rejected(ValueError, 'relabel_claims first', lambda: self.retire({'claim_id': claim, 'split_into': PARTS}, approval=approval))
        self.relabel(claim, approval=approval); words = approval['approval_sources'][0]
        self.rejected(PermissionError, 'their word', lambda: self.retire({'claim_id': claim, 'split_into': PARTS}))
        yes = self.owner('Fictional owner: yes, split it.')
        result = self.retire({'claim_id': claim, 'split_into': PARTS}, approval=yes)['claims'][0]
        place, stage = result['replaced_by']
        self.assertEqual([p['approval'] for p in result['split_into']], ['explicit', 'none'])
        self.assertEqual(self.matched(), {place, stage})
        place, stage = self.read(place), self.read(stage)
        self.assertEqual((place['value'], stage['value']), ({'title': 'Tidal Atlas', 'shelf': 'Mine', 'checked_on': None}, 'ready'))
        self.assertEqual((place['sources'], stage['sources']), ([self.source, words], [self.ready]))
        self.assertEqual(place['approval_sources'], [words])  # the words behind the shelf, not the yes to splitting
        self.assertEqual({f: u['approval'] for f, u in place['field_updates'].items()},
                         {'title': 'none', 'checked_on': 'none', 'shelf': 'explicit'})
        self.assertEqual((stage['original_authors'], stage['origin']), (['Library desk'], 'agent_derived'))
        self.assertEqual((stage['split_from']['claim_id'], stage['capture_method']), (claim, 'split'))
        # The part nobody approved moves on without the owner; the approved one does not.
        self.assertEqual(self.agent.update_claim(self.op(), stage['claim_id'], [self.notice('Lent.')], 'Lent', self.rev(),
                                                 value='lent')['result']['approval'], 'none')
        self.rejected(PermissionError, 'only with their word', lambda: self.update(place['claim_id'], {'title': 'X'}, self.source))
        # Withdrawing the yes to the split changes no claim, and its record stops showing the reason.
        self.withdraw(yes['approval_sources'][0])
        self.assertEqual(self.matched(), {place['claim_id'], stage['claim_id']})
        change = self.history(place['claim_id'])['changes'][-1]
        self.assertEqual((change['approval_evidence'], change.get('reason')), ('withdrawn', None))

    def test_withdrawing_a_source_after_a_split_hides_only_the_part_that_rests_on_it(self):
        claim = self.shelve(); ready = self.notice(); self.update(claim, {'stage': 'ready'}, ready)
        place, stage = self.retire({'claim_id': claim, 'split_into': PARTS})['claims'][0]['replaced_by']
        self.withdraw(ready)
        view = self.agent.query_domain('library', include_history=True)
        self.assertEqual(([c['claim_id'] for c in view['matches']], [g['claim_id'] for g in view['gaps']], view['history']),
                         ([place], [stage], []))
        self.assertEqual(self.history(claim)['versions'][-1]['status'], 'source_unavailable')
        change = self.history(claim)['changes'][0]
        self.rejected(ValueError, 'neither', lambda: self.undo(change))

    def test_undoing_a_split_restores_the_claim_and_retires_its_parts_in_one_step(self):
        claim = self.shelve(); change = self.retire({'claim_id': claim, 'split_into': PARTS})
        parts = set(change['claims'][0]['replaced_by'])
        result = self.undo(change)
        self.assertEqual((result['restored'], set(result['retired'])), ([claim], parts))
        self.assertEqual(self.matched(), {claim})
        self.assertEqual({c['claim_id'] for c in self.agent.query_domain('library', include_history=True)['history']}, parts)
        # It can be split again, and a part that changed since blocks undo.
        again = self.retire({'claim_id': claim, 'split_into': PARTS}); stage = again['claims'][0]['replaced_by'][1]
        self.agent.update_claim(self.op(), stage, [self.notice()], 'Ready', self.rev(), value='ready')
        self.rejected(ValueError, 'changed again', lambda: self.undo(again))

    def test_a_split_or_replacement_that_would_lose_facts_is_refused(self):
        claim = self.shelve(); other = self.loan(boot=False, value={**VALUE, 'title': 'Other'})
        cases = {
            'a field left out silently': {'split_into': PARTS[:1]},
            'an unknown field': {'split_into': [{'predicate': 'place', 'fields': [*VALUE, 'colour']}]},
            'kept and left out': {'split_into': PARTS, 'leave_out': ['stage']},
            'undeclared predicate': {'split_into': [PARTS[0], {'predicate': 'standing', 'fields': ['stage']}]},
            'unfit value': {'split_into': [{'predicate': 'place', 'fields': [*VALUE]}]},
            'dates where none belong': {'split_into': [{**PARTS[0], 'effective_from': '2026-12-01'}, PARTS[1]]},
            'an unknown replacement': {'replaced_by': ['cl-' + '0' * 24]}, 'itself': {'replaced_by': [claim]},
            'leave_out alone': {'leave_out': ['stage']}, 'no parts': {'split_into': []},
            'a value from the caller': {'split_into': [{**PARTS[0], 'value': 'x'}, PARTS[1]]},
        }
        for label, item in cases.items():
            with self.subTest(label):
                self.rejected(ValueError, '', lambda: self.retire({'claim_id': claim, **item}))
        self.rejected(ValueError, 'same call', lambda: self.retire(
            {'claim_id': claim, 'replaced_by': [other]}, {'claim_id': other, 'replaced_by': [claim]}))
        self.assertEqual(self.retire({'claim_id': claim, 'split_into': PARTS[1:], 'leave_out': ['title', 'shelf', 'checked_on']})
                         ['claims'][0]['split_into'][0]['predicate'], 'stage')

    def test_a_dated_part_joins_the_timeline_of_its_predicate(self):
        claim = self.shelve()
        stage = self.retire({'claim_id': claim, 'split_into': [PARTS[0], {**PARTS[1], 'effective_from': '2026-12-01'}]}
                            )['claims'][0]['replaced_by'][1]
        later = self.agent.capture_claim(self.op(), 'library', 'Tidal Atlas', 'stage', 'ready', [self.notice()], self.rev(),
                                         effective_from='2026-12-04')['result']['claim_id']
        self.assertIn(later, self.matched())
        self.assertEqual(self.agent.query_domain('library', predicate='stage', at='2026-12-02')['matches'][0]['claim_id'], stage)

    def test_retiring_what_the_user_approved_needs_the_present_users_word(self):
        claim = self.loan(); self.approve(claim, {'stage': 'ready'}); words = self.owner()
        moved = self.loan(boot=False, value={**VALUE, 'title': 'Moved'}); self.move(moved, self.rule())
        plain = self.loan(boot=False, value={**VALUE, 'title': 'Plain'})
        for held in (claim, moved):
            self.rejected(PermissionError, 'their word', lambda: self.retire({'claim_id': plain}, {'claim_id': held}))
        for engine in (self.scheduled, self.w, Evolution(self.root)):
            self.rejected(PermissionError, '', lambda: self.retire({'claim_id': claim}, engine=engine, approval=words))
            self.rejected(PermissionError, '', lambda: self.retire({'claim_id': plain}, engine=engine))
        for level in ('standing', 'proposed'):
            self.rejected(ValueError, 'approval is', lambda: self.agent.retire_claims(
                self.op(), [{'claim_id': plain}], 'No', self.rev(), approval=level))
        # One yes covers the set, and undoing it needs the user again. Part of the set can be undone alone.
        change = self.retire(*({'claim_id': c} for c in (claim, moved, plain)), approval=words)
        self.assertEqual(self.view()['matches'], [])
        self.rejected(PermissionError, 'their word', lambda: self.undo(change, claim_ids=[plain]))
        self.undo(change, approval=words, claim_ids=[plain]); self.assertNotIn(claim, self.e.store.read()[1]['claims'])
        self.undo(change, approval=words)
        self.assertEqual({self.read(c)['approval'] for c in (claim, moved, plain)}, {'explicit', 'standing', 'none'})
        self.rejected(ValueError, 'already undone', lambda: self.undo(change, approval=words))

    def test_retiring_settles_open_questions_and_repairs_about_the_claim(self):
        claim = self.loan(); proposal = self.propose(claim, {'stage': 'ready'})['proposal_id']
        repair = self.e.request_claim_repair(self.op(), claim, 'Fictional doubt', self.rev())['result']
        self.assertEqual(self.retire({'claim_id': claim})['claims'][0]['superseded_proposals'], [proposal])
        state = self.e.store.read()[1]
        self.assertEqual((self.proposed(), state['repairs'][repair['repair_id']]['status'],
                          state['jobs'][repair['work_id']]['status']), ([], 'superseded', 'cancelled'))
        self.assertEqual(self.core.get_context(claim)['matches'], [])

    def test_a_retired_claim_is_found_by_its_subjects_name_in_history(self):
        person = self.owner()['approved_by']
        claim = self.agent.capture_claim(self.op(), 'library', person, 'loan', VALUE, [self.source], self.rev())['result']['claim_id']
        self.retire({'claim_id': claim})
        found = self.agent.query_domain('library', query='Fictional owner', include_history=True)
        self.assertEqual((found['matches'], [c['claim_id'] for c in found['history']]), ([], [claim]))

    def test_a_retry_repeats_nothing_and_refusals_say_nothing_of_the_call(self):
        kept, extra = self.duplicate(); revision = self.rev()
        call = lambda: self.agent.retire_claims('fixture-retire', [{'claim_id': extra, 'replaced_by': [kept]}], 'Private why', revision)
        self.assertEqual(call(), call())
        for item in ({'claim_id': kept, 'split_into': [{'predicate': 'place', 'fields': ['private-field']}]},
                     {'claim_id': kept, 'replaced_by': ['private-id']}, {'claim_id': 'private-claim'}, {'claim_id': extra}):
            with self.assertRaises(ValueError) as caught:
                self.agent.retire_claims(self.op(), [item], 'Private why', self.rev())
            for text in ('rivate', 'Tidal', kept, extra):
                self.assertNotIn(text, str(caught.exception))


if __name__ == '__main__':
    unittest.main()
