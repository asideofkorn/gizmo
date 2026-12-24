"""Drafting and checking a contract for a domain with more claims than one assignment can carry (fictional data)."""
import copy
import json
import unittest
from unittest.mock import patch

import test_evolution as baseline
import evolution_sample
import read_session
from evolution import MAX_CONTEXT_CHARS

WIDE = {'predicates': {**baseline.OLD['predicates'],
    'gig': {'value_type': 'object', 'cardinality': 'one', 'temporal': False, 'required': ['venue'], 'fields': {
        'venue': 'string', 'fee': {'type': 'number', 'nullable': True}, 'tags': {'type': 'array', 'items': 'string', 'max_items': 8},
        'terms': {'type': 'object', 'fields': {'notes': 'string', 'cap': {'type': 'number', 'nullable': True}}}}},
    'gig_stage': {'value_type': 'string', 'cardinality': 'one', 'temporal': True}}}


class SampleTests(unittest.TestCase):
    setUp = baseline.EvolutionTests.setUp
    op = baseline.EvolutionTests.op
    boot = baseline.EvolutionTests.boot
    claim = baseline.EvolutionTests.claim

    def rev(self): return self.e.discover_evolution(include_details=False)['revision']

    def large(self, count=200, rare=True):
        """A domain with a contract and `count` claims it does not cover, added in one write to keep the test quick."""
        self.boot(); fits = self.claim('employer', 'Example Labs')
        def add(state, _):
            row = state['claims'][fits]
            for index in range(count):
                claim_id = f'cl-{index:024d}'
                value, predicate, start = {'venue': f'Hall {index}', 'fee': index}, 'gig', None
                if index % 4 == 1: value, predicate, start = 'Booked', 'gig_stage', '2026-12-01'
                if index % 4 == 2: value = {'venue': f'Hall {index}', 'terms': {'notes': 'Door split'}}
                if rare and index == count - 1:
                    value = {'venue': 'Last hall', 'fee': None, 'tags': ['late', 'outdoor'], 'terms': {'notes': 'x', 'cap': None}}
                    predicate, start = 'gig', None
                new = copy.deepcopy(row); new['claim_id'] = claim_id
                for target in (new, *new['versions']):
                    for key, item in (('claim_id', claim_id), ('subject', f'Act {index}'), ('predicate', predicate),
                                      ('value', value), ('effective_from', start)):
                        if key in target: target[key] = copy.deepcopy(item)
                state['claims'][claim_id] = new
        self.e.store.transact(self.op(), {}, self.rev(), add)
        self.e.nominate_domain(self.op(), 'people', 'Gigs need dated stages kept apart from their terms.', self.rev())
        return count + 1

    def assignment(self, kind='domain-draft'):
        work = next(j for j in self.w.list_evolution_work()['eligible'] if j['type'] == kind)['work_id']
        attempt = self.w.claim_evolution_work(self.op(), work)['result']['attempt']
        return work, attempt, self.read(work, attempt)

    def read(self, work, attempt):
        with read_session.scope():  # as the gateway runs every read
            return self.w.get_evolution_work(work, attempt)['inputs']

    def test_a_large_domain_is_drafted_checked_and_promoted_over_every_claim(self):
        total = self.large(600)
        _, before = self.e.store.read()
        work, attempt, _ = self.assignment()
        self.w.submit_evolution_result(self.op(), work, attempt, {'contract': WIDE, 'rationale': 'Keep dated stages apart.'})
        work, attempt, inputs = self.assignment('domain-evaluate')
        self.assertNotIn('claims', inputs)
        result = self.w.submit_evolution_result(self.op(), work, attempt, {'candidate_id': inputs['candidate_id']})['result']
        checked = result['validation']
        self.assertTrue(checked['passed'])
        self.assertEqual((checked['claim_count'], len(checked['resolved_claim_ids']), checked['remaining_model_gaps']), (total, 600, 0))
        self.e.review_domain_change(self.op(), inputs['candidate_id'], True, 'Reviewed', self.rev())
        with read_session.scope():
            view = self.e.query_domain('people', limit=1)
        self.assertEqual((view['total_counts']['matches'], view['total_counts']['provisional']), (total, 0))
        _, after = self.e.store.read(); self.assertEqual(after['claims'], before['claims'])

    def test_the_summary_covers_every_claim_even_where_the_sample_does_not(self):
        total = self.large(400)
        _, _, inputs = self.assignment()
        self.assertEqual(inputs['context_format'], evolution_sample.FORMAT)
        self.assertLess(len(inputs['claims']), total)
        self.assertEqual(inputs['claim_counts'], {'domain': total, 'summarized': total, 'sampled': len(inputs['claims']),
                                                  'source_unavailable': 0})
        gig, stage = inputs['claim_summary']['gig'], inputs['claim_summary']['gig_stage']
        self.assertEqual(sum(item['claims'] for item in inputs['claim_summary'].values()), total)
        self.assertEqual(gig['gaps'], {'undeclared_predicate': gig['claims']})
        self.assertEqual(gig['fields']['venue'], {'present': gig['claims'], 'types': {'string': gig['claims']}})
        self.assertEqual(gig['fields']['fee']['types']['null'], 1)
        self.assertEqual(gig['fields']['tags'], {'present': 1, 'types': {'array': 1}, 'item_types': {'string': 2}, 'longest_list': 2})
        self.assertEqual(gig['fields']['terms']['fields']['cap'], {'present': 1, 'types': {'null': 1}})
        self.assertEqual((stage['value_types'], stage['dated']), ({'string': stage['claims']}, stage['claims']))
        self.assertEqual(inputs['claim_summary']['employer']['gaps'], {})

    def test_every_kind_of_claim_is_sampled_and_the_budget_holds(self):
        self.large(400)
        _, _, inputs = self.assignment()
        self.assertLessEqual(len(inputs['claims']), evolution_sample.MAX_SAMPLE)
        self.assertLessEqual(len(json.dumps(inputs, ensure_ascii=False)), MAX_CONTEXT_CHARS)
        self.assertEqual({row['predicate'] for row in inputs['claims']}, {'employer', 'gig', 'gig_stage'})
        self.assertTrue(any(row['value'].get('tags') for row in inputs['claims'] if row['predicate'] == 'gig'), 'rare shape')
        for row in inputs['claims']:
            self.assertEqual(row.get('gap'), None if row['predicate'] == 'employer' else 'undeclared_predicate')
            for position in row['source_evidence_indices']:
                self.assertIn('Rowan works', inputs['source_evidence'][position]['content'])
        self.assertIn('dated stages', inputs['candidate']['reason'])
        self.assertNotIn('source_bindings', inputs['candidate'])
        self.assertNotIn('validation', inputs['active_contract'])
        self.assertEqual(inputs['active_contract']['contract'], baseline.OLD)

    def test_long_claims_and_long_passages_are_cut_from_the_sample_not_refused(self):
        self.large(200)
        original = self.w._sources
        def long(refs, include_content=False, **kwargs):
            rows = original(refs, include_content=include_content)
            for row in rows:
                if include_content: row['content'] = 'Long fictional passage. ' * 2000
            return evolution_sample.trimmed(rows) if kwargs else rows
        with patch.object(self.w, '_sources', side_effect=long):
            _, _, inputs = self.assignment()
        self.assertTrue(all('content' not in row and row['content_characters'] > 20000 for row in inputs['source_evidence']))
        self.assertTrue(inputs['claims'])
        with patch('evolution.MAX_CONTEXT_CHARS', 9000):
            work = self.e.store.read()[1]['jobs']; work = next(k for k, v in work.items() if v['status'] == 'claimed')
            fewer = self.read(work, 1)
        self.assertTrue(0 < len(fewer['claims']) < len(inputs['claims']))
        self.assertEqual(fewer['claim_summary'], inputs['claim_summary'])

    def test_a_passage_too_long_for_a_worker_is_listed_by_length(self):
        saved = self.core.capture_input(operation_id='long', title='Long fictional page', input_type='observation',
            content='Word ' * 6000, author='Fixture source', captured='2026-12-03', coverage='full', tags=['fixture'],
            expected_revision=self.core.discover()['revision'])
        source = {'source_id': saved['result']['source_id'], 'revision': saved['revision'], 'locator': 'line 1'}
        with self.assertRaisesRegex(ValueError, '20,000-character'):
            self.w._sources([source], include_content=True)
        row = evolution_sample.trimmed(self.w._sources([source], include_content=True, trim=True))[0]
        self.assertNotIn('content', row)
        self.assertGreater(row['content_characters'], 20000)

    def test_a_contract_that_misses_an_unsampled_claim_still_fails_the_check(self):
        self.large(400)
        work, attempt, inputs = self.assignment()
        short = copy.deepcopy(WIDE); del short['predicates']['gig']['fields']['tags']; del short['predicates']['employer']
        self.w.submit_evolution_result(self.op(), work, attempt, {'contract': short, 'rationale': 'Misses two shapes.'})
        work, attempt, inputs = self.assignment('domain-evaluate')
        checked = self.w.submit_evolution_result(self.op(), work, attempt, {'candidate_id': inputs['candidate_id']})['result']['validation']
        self.assertFalse(checked['passed'])
        self.assertEqual((len(checked['lost_claim_ids']), checked['remaining_model_gap_reasons']),
                         (1, {'object_fields': 1, 'undeclared_predicate': 1}))
        with self.assertRaisesRegex(ValueError, 'preservation'):
            self.e.review_domain_change(self.op(), inputs['candidate_id'], True, 'No', self.rev())

    def test_values_whose_source_was_withdrawn_reach_neither_summary_nor_sample(self):
        total = self.large(200)
        original = self.w._evidence
        def gone(claim):
            rows = original(claim)
            return [{**row, 'availability': 'withdrawn'} for row in rows] if claim['predicate'] == 'gig_stage' else rows
        with patch.object(self.w, '_evidence', side_effect=gone):
            _, _, inputs = self.assignment()
        self.assertNotIn('gig_stage', inputs['claim_summary'])
        self.assertNotIn('Booked', json.dumps({k: v for k, v in inputs.items() if k != 'candidate'}))
        self.assertEqual(inputs['claim_counts']['source_unavailable'], total - inputs['claim_counts']['summarized'])

    def test_an_older_correction_without_sources_is_sampled_too(self):
        self.large(200)
        claim_id = f'cl-{199:024d}'
        baseline.legacy_correction(self.e, self.op(), claim_id, {'venue': 'Corrected hall', 'encore': True}, 'Fictional correction')
        self.e.nominate_domain(self.op(), 'people', 'After a correction', self.rev())
        _, _, inputs = self.assignment()
        row = next(row for row in inputs['claims'] if row['claim_id'] == claim_id)
        self.assertEqual((row['source_evidence_indices'], row['approval'], row['gap']), ([], 'explicit', 'undeclared_predicate'))
        self.assertEqual(inputs['claim_summary']['gig']['fields']['encore'], {'present': 1, 'types': {'boolean': 1}})

    def test_a_domain_within_the_limit_still_gets_every_claim(self):
        self.boot(); self.claim('employer', 'Example Labs'); self.claim('gig', {'venue': 'Hall'})
        _, _, inputs = self.assignment()
        self.assertEqual((inputs['context_format'], len(inputs['claims'])), ('claim_evidence_refs_v3', 2))
        self.assertNotIn('claim_summary', inputs)


if __name__ == '__main__':
    unittest.main()
