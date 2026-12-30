"""Synthetic sealed-batch readiness and nested-range preservation regressions."""
import copy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import jsonschema

from core import Core
from evolution import Evolution, contract_checked, digest, projected
from test_evolution import git, owner_word


RANGE = {'estimate': {'minimum': 3, 'maximum': 5, 'unit': 'hours', 'qualifier': 'about'}}
CONTRACT = {'predicates': {'study_time': {
    'value_type': 'object', 'cardinality': 'many', 'temporal': False,
    'required': ['estimate'], 'fields': {'estimate': {
        'type': 'object',
        'fields': {'minimum': 'number', 'maximum': 'number', 'unit': 'string', 'qualifier': 'string'},
        'required': ['minimum', 'maximum', 'unit', 'qualifier'],
        'ordered_bounds': ['minimum', 'maximum'],
    }},
}}}


class SealedBatchTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / '.gizmo-workspace').touch()
        git(self.root, 'init', '-q')
        git(self.root, 'add', '.')
        git(self.root, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', 'seed')
        self.now = [10.0]
        self.core = Core(self.root, writable=True)
        self.operator = Evolution(self.root, writable=True, can_execute=True, clock=lambda: self.now[0])
        self.worker = self.connect('worker')
        self.n = 0
        saved = self.core.capture_input(
            operation_id='fixture-input', title='Synthetic study estimates', input_type='observation',
            content='Workshop A takes about 3–5 hours.\nWorkshop B takes roughly 2–4 weeks.\nWorkshop C varies.',
            author='Fictional coordinator', coverage='full', tags=['fixture'],
            captured='2026-01-01', expected_revision=self.core.discover()['revision'],
        )
        self.source = {'source_id': saved['result']['source_id'], 'revision': saved['revision']}

    def connect(self, worker_id, *, repair_reviewer=False):
        return Evolution(self.root, writable=True, worker_id=worker_id, repair_reviewer=repair_reviewer,
                         clock=lambda: self.now[0])

    def revision(self):
        return self.operator.discover_evolution(include_details=False)['revision']

    def op(self):
        self.n += 1
        return f'fixture-{self.n}'

    def binding(self, line):
        return {**self.source, 'locator': f'line {line}'}

    def root_spec(self, line, work_type='claim-extract', **extra):
        return {'work_type': work_type, 'sources': [self.binding(line)], **extra}

    def open(self, specs, domain='learning'):
        return self.operator.enqueue_evolution_batch(self.op(), domain, specs, self.revision())['result']

    def view(self, batch_id=None):
        return self.operator.get_evolution_batch('learning', batch_id)

    def claim(self, work_id, worker=None):
        worker = worker or self.worker
        return worker.claim_evolution_work(self.op(), work_id)['result']['attempt']

    def submit(self, work_id, attempt, result, worker=None):
        worker = worker or self.worker
        return worker.submit_evolution_result(self.op(), work_id, attempt, result)['result']

    def extraction(self, line, value=RANGE):
        return {'claims': [{'subject': f'Workshop {line}', 'predicate': 'study_time',
                            'value': copy.deepcopy(value), 'sources': [self.binding(line)]}]}

    def work(self, kind):
        return [job['work_id'] for job in self.worker.list_evolution_work()['eligible'] if job['type'] == kind]

    def draft(self, contract=CONTRACT):
        [draft] = self.work('domain-draft')
        return self.submit(draft, self.claim(draft), {'contract': contract, 'rationale': 'Synthetic shape review.'})

    def evaluate(self, drafted):
        work_id = drafted['next_work_id']
        return self.submit(work_id, self.claim(work_id), {'candidate_id': drafted['candidate_id']})

    def test_roots_then_review_gates_closed_admission_through_activation(self):
        # Reproduce unbatched draft eligibility, then prove admission fences it.
        manual = self.operator.capture_claim(self.op(), 'learning', 'Workshop 1', 'study_time',
                                             RANGE, [self.binding(1)], self.revision())['result']
        obsolete = manual['nomination']['work_id']
        obsolete_attempt = self.claim(obsolete)
        specs = [self.root_spec(1), self.root_spec(2)]
        admission_op, opening_revision = self.op(), self.revision()
        opening = self.operator.enqueue_evolution_batch(admission_op, 'learning', specs, opening_revision)
        batch = opening['result']
        first, second = batch['root_work_ids']
        self.assertEqual(batch['next_action'], 'complete_roots')
        self.assertEqual(self.work('domain-draft'), [])
        with self.assertRaisesRegex(ValueError, 'current batch candidate'):
            self.claim(obsolete)
        with self.assertRaisesRegex(ValueError, 'lease expired'):
            self.submit(obsolete, obsolete_attempt, {'contract': CONTRACT, 'rationale': 'An obsolete draft.'})
        # PostgreSQL personal coordination finishes the workspace batch first.
        if getattr(self.operator.store, 'is_postgres', False):
            with self.assertRaisesRegex(ValueError, 'Admission is closed'):
                self.open([self.root_spec(1)], domain='unrelated')
        else:
            self.open([self.root_spec(1)], domain='unrelated')

        claim_op = self.op()
        claimed = self.worker.claim_evolution_work(claim_op, first)
        restarted = self.connect('worker')
        self.assertEqual(restarted.claim_evolution_work(claim_op, first), claimed)
        first_attempt = claimed['result']['attempt']
        restarted.checkpoint_evolution_work(self.op(), first, first_attempt, 'Before submit.')
        self.assertEqual(restarted.list_evolution_work()['in_flight'][0]['attempt'], first_attempt)
        self.assertEqual(restarted.get_evolution_work(first, first_attempt)['checkpoint'], 'Before submit.')
        submit_op, result = self.op(), self.extraction(1)
        original = restarted.submit_evolution_result(submit_op, first, first_attempt, result)
        self.assertEqual(self.connect('worker').submit_evolution_result(submit_op, first, first_attempt, result), original)
        self.assertEqual(self.operator.enqueue_evolution_batch(admission_op, 'learning', specs, opening_revision), opening)
        self.assertEqual(self.work('domain-evaluate'), [])
        self.assertEqual(self.work('domain-draft'), [])
        self.assertEqual(self.view()['blockers']['roots'], [{'work_id': second, 'status': 'ready'}])

        second_value = {'estimate': {'minimum': 2, 'maximum': 4, 'unit': 'weeks', 'qualifier': 'roughly'}}
        self.submit(second, self.claim(second), self.extraction(2, second_value))
        [draft] = self.work('domain-draft')
        attempt = self.claim(draft)
        pinned = self.worker.get_evolution_work(draft, attempt)
        self.assertEqual(pinned['spec']['version'], 4)
        draft_result = {'contract': CONTRACT, 'rationale': 'Preserve exact values, units, and qualifiers.'}
        jsonschema.validate(draft_result, pinned['spec']['output_schema'])
        submitted = self.submit(draft, attempt, draft_result)
        evaluated = self.evaluate(submitted)
        self.assertTrue(evaluated['validation']['passed'])
        self.assertEqual(self.view()['next_action'], 'review')
        self.assertEqual(self.work('domain-draft'), [])
        self.assertEqual(self.work('domain-evaluate'), [])
        with self.assertRaisesRegex(ValueError, 'Admission is closed'):
            self.open([self.root_spec(3)])
        with self.assertRaisesRegex(ValueError, 'Admission is closed'):
            self.operator.enqueue_evolution_work(self.op(), 'claim-extract', 'learning', [self.binding(3)], self.revision())
        reviewer = self.connect('reviewer', repair_reviewer=True)
        with self.assertRaises(PermissionError):
            reviewer.review_domain_change(self.op(), submitted['candidate_id'], True, 'Unauthorized.', self.revision())

        approval_op, before = self.op(), self.revision()
        promotion = self.operator.review_domain_change(approval_op, submitted['candidate_id'], True, 'Fixture approval.', before)
        self.assertEqual(self.operator.review_domain_change(approval_op, submitted['candidate_id'], True, 'Fixture approval.', before), promotion)
        self.assertEqual(self.view(batch['batch_id'])['status'], 'promoted')
        self.assertEqual(self.view()['status'], 'not_found')
        actual = self.operator.query_domain('learning')['matches']
        worker_claims = [entry for entry in actual if entry['capture_method'] == 'directed']
        self.assertEqual(len(worker_claims), 2)
        self.assertEqual({x['subject']: x['value'] for x in worker_claims}, {'Workshop 1': RANGE, 'Workshop 2': second_value})
        self.assertEqual({x['sources'][0]['locator'] for x in actual}, {'line 1', 'line 2'})
        self.assertTrue(all(x['original_authors'] == ['Fictional coordinator'] for x in actual))
        self.assertNotEqual(self.open([self.root_spec(3)])['batch_id'], batch['batch_id'])

    def test_batch_repairs_wait_for_roots_even_with_an_explicit_request(self):
        first, second = self.open([self.root_spec(1), self.root_spec(2)])['root_work_ids']
        submitted = self.submit(first, self.claim(first), self.extraction(1))
        repair = self.operator.request_claim_repair(self.op(), submitted['claim_ids'][0],
                                                    'Check original qualifier.', self.revision())['result']
        with self.assertRaisesRegex(ValueError, 'roots must finish'):
            self.claim(repair['work_id'])
        self.submit(second, self.claim(second), self.extraction(2))
        self.assertEqual(self.work('domain-draft'), [])
        self.assertEqual(self.work('claim-repair'), [repair['work_id']])
        self.assertEqual(self.view()['next_action'], 'finish_repairs')

    def test_batch_reconciliation_never_repairs_a_claim_the_user_approved(self):
        claim = self.operator.capture_claim(self.op(), 'learning', 'Workshop 1', 'study_time', RANGE,
                                            [self.binding(1)], self.revision())['result']['claim_id']
        writer = Evolution(self.root, writable=True)
        writer.correct_claim(self.op(), claim, {'estimate': {**RANGE['estimate'], 'qualifier': 'exactly'}},
                             'Fictional owner says exactly', self.revision(), **owner_word(self.core))
        batch = self.open([self.root_spec(1, 'claim-reconcile', claim_ids=[claim])])
        [work] = batch['root_work_ids']
        result = self.submit(work, self.claim(work), {'claim_ids': [claim], 'disposition': 'contradicted',
                                                      'rationale': 'Fictional source says about.'})
        self.assertEqual(result['repairs'], [])
        view = self.view(batch['batch_id'])
        self.assertEqual(view['next_action'], 'resolve_blocker_or_close')
        self.assertEqual(view['repair_statuses'], {})

    def test_batch_extraction_follows_dated_succession_and_never_outranks_an_approval(self):
        contract = {'predicates': {'phase': {'value_type': 'string', 'cardinality': 'one', 'temporal': True}}}
        self.operator.bootstrap_domain(self.op(), 'learning', contract, 'Reviewed fictional contract', self.revision())
        writer = Evolution(self.root, writable=True)
        approved = writer.capture_claim(self.op(), 'learning', 'Workshop 1', 'phase', 'planning', [self.binding(1)],
                                        self.revision(), effective_from='2026-01-05', approval='explicit',
                                        **owner_word(self.core))['result']['claim_id']
        batch = self.open([self.root_spec(1)])
        [work] = batch['root_work_ids']
        claim = {'subject': 'Workshop 1', 'predicate': 'phase', 'sources': [self.binding(1)]}
        same, later = self.submit(work, self.claim(work), {'claims': [
            {**claim, 'value': 'cancelled', 'effective_from': '2026-01-05'},
            {**claim, 'value': 'running', 'effective_from': '2026-02-01'}]})['claim_ids']
        view = self.operator.query_domain('learning', include_history=True)
        self.assertEqual([row['claim_id'] for row in view['matches']], [later])
        self.assertEqual([(row['claim_id'], row['closed_by']) for row in view['history']], [(approved, later)])
        self.assertEqual([(row['claim_id'], row['reason']) for row in view['provisional']],
                         [(same, 'cardinality_conflict')])

    def test_existing_contract_can_close_batch_without_a_domain_change(self):
        self.operator.bootstrap_domain(self.op(), 'learning', CONTRACT, 'Fixture approval.', self.revision())
        batch = self.open([self.root_spec(1)])
        [work_id] = batch['root_work_ids']
        self.submit(work_id, self.claim(work_id), self.extraction(1))
        self.assertEqual(self.view(batch['batch_id'])['status'], 'no_model_gap')
        self.assertEqual(self.view(batch['batch_id'])['next_action'], 'none')
        self.assertEqual(self.work('domain-draft'), [])
        self.open([self.root_spec(2)])

    def test_independent_repair_invalidates_draft_and_holds_same_domain_submissions(self):
        [work] = self.open([self.root_spec(1)])['root_work_ids']
        outdated = {'estimate': {**RANGE['estimate'], 'qualifier': 'exactly'}}
        extracted = self.submit(work, self.claim(work), self.extraction(1, outdated))
        [draft] = self.work('domain-draft')
        draft_attempt = self.claim(draft)
        repair = self.operator.request_claim_repair(self.op(), extracted['claim_ids'][0],
                                                    'Preserve the scope qualifier explicitly.', self.revision())['result']
        with self.assertRaisesRegex(ValueError, 'roots and source-grounded repairs'):
            self.submit(draft, draft_attempt, {'contract': CONTRACT, 'rationale': 'Pre-repair draft.'})
        repair_id = repair['work_id']
        repair_attempt = self.claim(repair_id)
        fixed = copy.deepcopy(RANGE)
        replacement = self.extraction(1, fixed)['claims'][0]
        proposed = self.submit(repair_id, repair_attempt, {'action': 'replace', 'reason': 'Keep the approximation.', 'replacement': replacement})
        review_id = proposed['next_work_id']
        self.assertEqual(self.view()['next_action'], 'finish_repairs')
        same_id_reviewer = self.connect('worker', repair_reviewer=True)
        with self.assertRaisesRegex(ValueError, 'cannot review their own'):
            self.claim(review_id, same_id_reviewer)
        reviewer = self.connect('reviewer', repair_reviewer=True)
        approved = self.submit(review_id, self.claim(review_id, reviewer),
                               {'decision': 'approve', 'reason': 'Original approximate bounds and units are retained.',
                                'evidence': [self.binding(1)]}, reviewer)
        self.assertEqual(approved['disposition'], 'applied')
        self.assertEqual(self.view()['next_action'], 'draft')
        self.assertEqual(list(self.view()['candidate_statuses'].values()), ['superseded', 'nominated'])
        drafted = self.draft()
        self.assertTrue(self.evaluate(drafted)['validation']['passed'])
        self.operator.review_domain_change(self.op(), drafted['candidate_id'], True, 'Fixture approval.', self.revision())
        [entry] = self.operator.query_domain('learning')['matches']
        self.assertEqual(entry['value'], fixed)
        self.assertEqual(entry['sources'], [self.binding(1)])
        self.assertEqual(entry['original_authors'], ['Fictional coordinator'])
        self.assertEqual(entry['origin'], 'agent_derived')
        self.assertFalse(entry['protected'])
        _, state = self.operator.store.read()
        first, second = state['claims'][entry['claim_id']]['versions']
        self.assertEqual(first['value'], outdated)
        self.assertEqual(second['review']['evidence'], [self.binding(1)])

    def test_unsupported_extraction_and_reversed_bounds_are_explicit(self):
        batch = self.open([self.root_spec(1)])
        [work] = batch['root_work_ids']
        attempt = self.claim(work)
        invalid_values = ({'range': {'bounds': {'minimum': 3}}}, {'mixed': ['hours', 3]}, ['hours', 3])
        for invalid in invalid_values:
            before = self.revision()
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, 'Unsupported extracted value shape'):
                self.submit(work, attempt, self.extraction(1, invalid))
            self.assertEqual(self.revision(), before)
        reversed_value = {'estimate': {**RANGE['estimate'], 'minimum': 6}}
        _, issue = projected({'predicate': 'study_time', 'value': reversed_value}, contract_checked(CONTRACT))
        self.assertEqual(issue, 'object_fields')
        self.submit(work, attempt, self.extraction(1, reversed_value))
        drafted = self.draft()
        evaluated = self.evaluate(drafted)
        self.assertFalse(evaluated['validation']['passed'])
        self.assertEqual(evaluated['validation']['remaining_model_gap_reasons'], {'object_fields': 1})
        self.assertEqual(self.view()['next_action'], 'review_or_close')
        self.assertEqual(self.view()['status'], 'active')
        self.assertEqual(self.operator.query_domain('learning')['provisional'][0]['value'], reversed_value)

    def test_expired_takeover_and_reviewed_abandonment_fence_attempts(self):
        batch = self.open([self.root_spec(1), self.root_spec(2)])
        first, _ = batch['root_work_ids']
        initial = self.claim(first)
        self.worker.checkpoint_evolution_work(self.op(), first, initial, 'Synthetic checkpoint.')
        self.now[0] += 301
        replacement = self.connect('replacement')
        current = self.claim(first, replacement)
        self.assertGreater(current, initial)
        self.assertEqual(replacement.get_evolution_work(first, current)['checkpoint'], 'Synthetic checkpoint.')
        with self.assertRaisesRegex(ValueError, 'lease expired'):
            self.submit(first, initial, self.extraction(1))
        close_op, revision = self.op(), self.revision()
        closed = self.operator.close_evolution_batch(close_op, 'learning', 'Fixture abandonment.', revision)
        self.assertEqual(self.operator.close_evolution_batch(close_op, 'learning', 'Fixture abandonment.', revision), closed)
        self.assertEqual(self.view(batch['batch_id'])['status'], 'abandoned')
        self.assertEqual({j['status'] for j in self.view(batch['batch_id'])['jobs']}, {'cancelled'})
        with self.assertRaisesRegex(ValueError, 'lease expired'):
            self.submit(first, current, self.extraction(1), replacement)
        self.assertEqual(self.operator.query_domain('learning')['provisional'], [])
        resumed = self.open([self.root_spec(1), self.root_spec(2)])
        self.assertNotEqual(resumed['batch_id'], batch['batch_id'])
        self.assertEqual([job['replaces_work_id'] for job in resumed['jobs']], batch['root_work_ids'])
        new_first, _ = resumed['root_work_ids']
        self.submit(new_first, self.claim(new_first), self.extraction(1))
        self.operator.close_evolution_batch(self.op(), 'learning', 'Finish this fixture early.', self.revision())
        with self.assertRaisesRegex(ValueError, 'distinct new assignments'):
            self.open([self.root_spec(1)])
        self.open([self.root_spec(2)])
        self.assertEqual(len(self.operator.query_domain('learning')['provisional']), 1)

    def test_unavailable_legacy_root_can_still_queue_but_cannot_enter_a_new_batch(self):
        self.core.withdraw_input(operation_id='fixture-withdraw', source_id=self.source['source_id'],
                                 reason='Fixture withdrawal.', expected_revision=self.core.discover()['revision'])
        before = self.revision()
        with self.assertRaisesRegex(ValueError, 'available pinned sources'):
            self.open([self.root_spec(1)])
        self.assertEqual(self.revision(), before)
        legacy = self.operator.enqueue_evolution_work(
            self.op(), 'claim-extract', 'learning', [self.binding(1)], before)['result']
        attempt = self.claim(legacy['work_id'])
        with self.assertRaisesRegex(ValueError, 'Bound evidence is unavailable'):
            self.submit(legacy['work_id'], attempt, self.extraction(1))
        self.assertEqual(self.operator.query_domain('learning')['provisional'], [])

    def test_source_withdrawal_between_evaluation_and_review_is_rejected(self):
        [work] = self.open([self.root_spec(1)])['root_work_ids']
        self.submit(work, self.claim(work), self.extraction(1))
        drafted = self.draft()
        self.evaluate(drafted)
        self.core.withdraw_input(operation_id='fixture-withdraw', source_id=self.source['source_id'],
                                 reason='Fixture withdrawal.', expected_revision=self.core.discover()['revision'])
        with self.assertRaisesRegex(ValueError, 'Pinned batch evidence is stale or unavailable'):
            self.operator.review_domain_change(self.op(), drafted['candidate_id'], True, 'Evidence is stale.', self.revision())
        self.assertEqual(self.view()['status'], 'active')
        self.assertEqual(self.view()['next_action'], 'reconcile_stale_batch_sources_or_close')

    def supplemental_source(self):
        saved = self.core.capture_input(
            operation_id=self.op(), title='Synthetic supporting note', input_type='observation',
            content='These are approximate study duration estimates.', author='Fictional editor',
            coverage='full', tags=['fixture'], captured='2026-01-01', expected_revision=self.core.discover()['revision'],
        )
        return {'source_id': saved['result']['source_id'], 'revision': saved['revision'], 'locator': 'line 1'}

    def withdraw(self, source):
        self.core.withdraw_input(operation_id=self.op(), source_id=source['source_id'],
                                 reason='Fixture withdrawal.', expected_revision=self.core.discover()['revision'])

    def test_uncited_batch_pin_withdrawal_blocks_activation_but_allows_abandonment(self):
        support = self.supplemental_source()
        [work] = self.open([{'work_type': 'claim-extract', 'sources': [self.binding(1), support]}])['root_work_ids']
        self.submit(work, self.claim(work), self.extraction(1))
        drafted = self.draft()
        self.assertTrue(self.evaluate(drafted)['validation']['passed'])
        candidate_id = drafted['candidate_id']
        _, state = self.operator.store.read()
        original_fingerprint = state['candidates'][candidate_id]['base_fingerprint']
        self.withdraw(support)
        self.assertEqual(original_fingerprint, self.operator._fingerprint(state, 'learning'))
        waiting = self.view()
        self.assertEqual(waiting['blockers']['sources'], [{**support, 'status': 'withdrawn', 'assignments': [{'work_id': work}]}])
        self.assertEqual(waiting['next_action'], 'reconcile_stale_batch_sources_or_close')
        with self.assertRaisesRegex(ValueError, 'Pinned batch evidence is stale or unavailable'):
            self.operator.review_domain_change(self.op(), candidate_id, True, 'Incorrect fixture approval.', self.revision())
        self.assertEqual(self.operator.query_domain('learning')['provisional'][0]['sources'], [self.binding(1)])
        self.operator.close_evolution_batch(self.op(), 'learning', 'Supporting input was withdrawn.', self.revision())
        self.assertEqual(self.view(waiting['batch_id'])['status'], 'abandoned')

    def test_uncited_batch_pin_withdrawal_blocks_no_model_gap_closure(self):
        support = self.supplemental_source()
        self.operator.bootstrap_domain(self.op(), 'learning', CONTRACT, 'Fixture approval.', self.revision())
        batch = self.open([{'work_type': 'claim-extract', 'sources': [self.binding(1), support]}, self.root_spec(2)])
        first, second = batch['root_work_ids']
        self.submit(first, self.claim(first), self.extraction(1))
        self.withdraw(support)
        last = self.submit(second, self.claim(second), self.extraction(2))
        self.assertEqual(last['nomination']['status'], 'deferred')
        self.assertEqual(self.view(batch['batch_id'])['status'], 'active')
        self.assertEqual(self.view()['next_action'], 'reconcile_stale_batch_sources_or_close')

    def test_legacy_nested_draft_is_superseded_without_changing_pinned_job(self):
        saved = self.operator.capture_claim(self.op(), 'learning', 'Workshop 1', 'study_time',
                                            RANGE, [self.binding(1)], self.revision())['result']
        created = saved['nomination']
        latest_id = created['candidate_id']
        old_id = 'ec-' + digest(['learning', created['base_fingerprint']])[:24]
        old_work = 'ew-' + digest(['domain-draft', 'learning', old_id])[:24]
        def seed_old(state, _):
            old = state['candidates'].pop(latest_id)
            job = state['jobs'].pop(old['work_id'])
            old.update(candidate_id=old_id, work_id=old_work)
            job.update(work_id=old_work, inputs={'candidate_id': old_id}, status='blocked')
            job['spec']['version'] = 3
            job['spec']['output_schema'] = self.operator._result_schema('domain-draft', draft_version=3)
            state['candidates'][old_id] = old
            state['jobs'][old_work] = job
            state['evolution_format'] = 3
        self.operator.store.transact(self.op(), {}, self.revision(), seed_old)
        revised = self.operator.nominate_domain(self.op(), 'learning', 'Use bounded nested shape.', self.revision())['result']
        self.assertEqual(revised['supersedes_candidate_id'], old_id)
        _, state = self.operator.store.read()
        self.assertEqual(state['jobs'][old_work]['spec']['version'], 3)
        self.assertEqual(state['jobs'][old_work]['status'], 'cancelled')
        self.assertEqual(state['jobs'][revised['work_id']]['spec']['version'], 4)
        self.assertEqual(self.operator.query_domain('learning')['provisional'][0]['value'], RANGE)
