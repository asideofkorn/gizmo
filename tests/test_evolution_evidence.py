"""Directed extraction evidence, identity, dates and coverage use fictional courses."""
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

from core import Core
from evolution import Evolution


DOMAIN = 'fictional-learning'
CONTRACT = {'predicates': {
    'session': {'value_type': 'object', 'cardinality': 'many', 'temporal': False,
                'required': ['title', 'time'], 'fields': {'title': 'string', 'time': 'string'}},
    'prepare': {'value_type': 'string', 'cardinality': 'many', 'temporal': False},
    'support': {'value_type': 'string', 'cardinality': 'many', 'temporal': False},
}}


class EvolutionEvidenceTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / '.gizmo-workspace').touch()
        for args in (('init', '-q'), ('add', '.'), ('-c', 'user.name=Fixture', '-c',
                     'user.email=fixture@example.invalid', 'commit', '-qm', 'seed')):
            subprocess.run(['git', '-C', str(self.root), *args], check=True, capture_output=True)
        self.core = Core(self.root, writable=True)
        self.operator = Evolution(self.root, writable=True, can_execute=True)
        self.worker = Evolution(self.root, writable=True, worker_id='proposer')
        self.operation = 0
        self.operator.bootstrap_domain(self.op(), DOMAIN, CONTRACT, 'Fixture', self.revision())

    def op(self):
        self.operation += 1
        return f'op-{self.operation}'

    def revision(self):
        return self.operator.discover_evolution(include_details=False)['revision']

    def source(self, body, *, title='Welcome lesson', author='Fictional faculty'):
        receipt = self.core.capture_input(self.op(), title, 'observation', body, 'full', author,
                                          '2030-12-01', ['fixture'], self.core.store.read()[0])
        return {'source_id': receipt['result']['source_id'], 'revision': receipt['revision']}

    def entity(self, label, source, aliases=(), distinct_from=()):
        row = self.core.capture_entity(self.op(), label, [source['source_id']], self.core.store.read()[0],
                                       kind='cohort', aliases=list(aliases), distinct_from=list(distinct_from))
        return row['result']['entity_id']

    def assignment(self, source, **scope):
        work_id = self.operator.enqueue_evolution_work(self.op(), 'claim-extract', DOMAIN,
                                                      [source], self.revision(), **scope)['result']['work_id']
        attempt = self.worker.claim_evolution_work(self.op(), work_id)['result']['attempt']
        return work_id, attempt

    def submit(self, assignment, claims, **result):
        return self.worker.submit_evolution_result(self.op(), *assignment, {'claims': claims, **result})['result']

    @staticmethod
    def claim(subject, predicate, value, source, **fields):
        return {'subject': subject, 'predicate': predicate, 'value': value, 'sources': [source], **fields}

    @staticmethod
    def line(source, number):
        return {**source, 'locator': f'line {number}'}

    def test_exact_cohort_recovers_multiple_documents_with_overlapping_titles(self):
        schedule = self.source('December 2031 cohort\nWelcome call, Dec 7 at 08:30 PST')
        prep = self.source('In this cohort, reading is optional.', author='Preparation publisher')
        support = self.source('Request recordings through the forum.', author='Support publisher')
        future = self.source('Welcome call, Dec 7 at 08:30 PST\nRead the outline before class.')
        unrelated = self.source('Welcome call, Dec 7 at 08:30 PST')
        first = self.entity('Forge Discovery 2031', schedule, ('Forge Discovery',))
        second = self.entity('Forge Discovery 2032', future, ('Forge Discovery',), (first,))
        other = self.entity('Birch Strategy 2031', unrelated)
        scheduled = self.line(schedule, 2)
        assignment = self.assignment(scheduled, subject_entity=first, context_sources=[self.line(schedule, 1)])
        context = self.worker.get_evolution_work(*assignment)
        self.assertEqual(context['spec']['version'], 2)
        self.assertEqual(context['inputs']['source_evidence'][0]['content'], 'Welcome call, Dec 7 at 08:30 PST')
        self.assertEqual(context['inputs']['context_evidence'][0]['content'], 'December 2031 cohort')
        self.assertNotIn('claims', context['inputs'])
        session = {'title': 'Welcome call', 'time': '08:30 PST'}
        self.submit(assignment, [self.claim(first, 'session', session, scheduled,
                                            claim_date={'month': 12, 'day': 7, 'year': 2031})])
        for subject, predicate, value, source in (
            (first, 'prepare', 'reading is optional', self.line(prep, 1)),
            (first, 'support', 'forum recordings', self.line(support, 1)),
            (second, 'session', session, self.line(future, 1)),
            (second, 'prepare', 'read the outline before class', self.line(future, 2)),
            (other, 'session', session, self.line(unrelated, 1)),
        ):
            extra = {'claim_date': {'month': 12, 'day': 7, 'year': None}} if subject == second and predicate == 'session' else {}
            self.submit(self.assignment(source, subject_entity=subject), [self.claim(subject, predicate, value, source, **extra)])
        reader = Evolution(self.root)
        selected = reader.query_domain(DOMAIN, query='Forge Discovery 2031')
        self.assertEqual(selected['subject_scope']['entity_id'], first)
        by_predicate = {claim['predicate']: claim for claim in selected['matches']}
        self.assertEqual(set(by_predicate), {'session', 'prepare', 'support'})
        self.assertEqual(by_predicate['prepare']['sources'], [self.line(prep, 1)])
        self.assertEqual(by_predicate['support']['original_authors'], ['Support publisher'])
        self.assertEqual(by_predicate['session']['sources'], [scheduled, self.line(schedule, 1)])
        self.assertEqual(by_predicate['session']['date_evidence']['date'], '2031-12-07')
        self.assertEqual(by_predicate['session']['value']['time'], '08:30 PST')
        future_view = reader.query_domain(DOMAIN, subject=second)['matches']
        self.assertEqual({claim['predicate'] for claim in future_view}, {'session', 'prepare'})
        self.assertEqual(next(item for item in future_view if item['predicate'] == 'session')['date_evidence'],
                         {'month': 12, 'day': 7, 'year': None, 'status': 'missing_year', 'context_sources': []})
        ambiguous = reader.query_domain(DOMAIN, query='Forge Discovery')
        self.assertEqual(ambiguous['subject_scope']['status'], 'ambiguous')
        self.assertEqual({item['entity_id'] for item in ambiguous['subject_scope']['candidates']}, {first, second})
        self.assertEqual(ambiguous['matches'], [])

    def test_context_rejects_cross_document_overreach_conflict_and_unavailable_source(self):
        source = self.source('Meeting block 2031\nSession Dec 7 at 08:30 PST\nMeeting block 2032\n'
                             'Session Jan 8, 2032 at 08:30 PST\nUnassigned notes')
        fact = self.line(source, 2)
        subject = self.entity('Birch Strategy December', source)
        elsewhere = self.source('Unrelated year 2030')
        with self.assertRaisesRegex(ValueError, 'pinned document'):
            self.assignment(fact, context_sources=[self.line(elsewhere, 1)])
        assignment = self.assignment(fact, subject_entity=subject,
                                     context_sources=[self.line(source, 1), self.line(source, 3)])
        session = {'title': 'Welcome call', 'time': '08:30 PST'}
        with self.assertRaisesRegex(ValueError, 'assigned subject'):
            self.submit(assignment, [self.claim('Lesson title', 'session', session, fact)])
        with self.assertRaisesRegex(ValueError, 'assigned locator'):
            self.submit(assignment, [self.claim(subject, 'session', session, self.line(source, 1))])
        with self.assertRaisesRegex(ValueError, 'conflicting'):
            self.submit(assignment, [self.claim(subject, 'session', session, fact,
                                                claim_date={'month': 12, 'day': 7, 'year': 2031})])
        self.submit(assignment, [self.claim(subject, 'session', session, fact,
                                            claim_date={'month': 12, 'day': 7, 'year': None})])
        january = self.line(source, 4)
        rollover = self.assignment(january, subject_entity=subject, context_sources=[self.line(source, 1)])
        self.submit(rollover, [self.claim(subject, 'session', session, january,
                                         claim_date={'month': 1, 'day': 8, 'year': 2032})])
        months = {item['date_evidence']['month']: item['date_evidence']
                  for item in self.operator.query_domain(DOMAIN, subject=subject)['matches']}
        self.assertEqual(months[12]['status'], 'conflicting_year')
        self.assertEqual(months[12]['context_sources'], [self.line(source, 1), self.line(source, 3)])
        self.assertEqual(months[1]['status'], 'year_in_fact_span')
        self.assertEqual(months[1]['date'], '2032-01-08')
        pending = self.assignment(fact, subject_entity=subject, context_sources=[self.line(source, 3)])
        self.core.withdraw_input(self.op(), source['source_id'], 'Withdraw fictional source', self.core.store.read()[0])
        with self.assertRaisesRegex(ValueError, 'unavailable'):
            self.worker.get_evolution_work(*pending)
        with self.assertRaisesRegex(ValueError, 'unavailable'):
            self.submit(pending, [self.claim(subject, 'session', session, fact)])

    def test_coverage_can_flag_valid_but_omitted_facts_and_preserves_exclusions(self):
        source = self.source('Welcome call\nModule A arrives Friday\nModule B is tentative\n'
                             'Optional orientation video\nUnassigned staff note')
        subject = self.entity('Forge Discovery 2033', source)
        span = {**source, 'locator': 'lines 1-4'}
        targets = [{'target_id': label, 'description': desc, 'source': self.line(source, line)}
                   for label, desc, line in [('welcome', 'welcome call', 1), ('module_a', 'release', 2),
                                             ('module_b', 'tentative release', 3), ('video', 'orientation', 4)]]
        outside = {'target_id': 'staff', 'description': 'out of scope', 'source': self.line(source, 5)}
        with self.assertRaisesRegex(ValueError, 'inside assigned'):
            self.assignment(span, coverage_targets=targets+[outside])
        row = self.operator.enqueue_evolution_batch(self.op(), DOMAIN, [
            {'work_type': 'claim-extract', 'sources': [span], 'subject_entity': subject, 'coverage_targets': targets},
        ], self.revision())['result']
        work_id = row['root_work_ids'][0]
        assignment = (work_id, self.worker.claim_evolution_work(self.op(), work_id)['result']['attempt'])
        claims = [self.claim(subject, 'session', {'title': 'Welcome call', 'time': 'not stated'}, self.line(source, 1))]
        with self.assertRaisesRegex(ValueError, 'covering fact citation'):
            self.submit(assignment, claims, coverage=[{'target_id': 'module_a', 'disposition': 'represented', 'claim_index': 0}])
        result = self.submit(assignment, claims, coverage=[
            {'target_id': 'welcome', 'disposition': 'represented', 'claim_index': 0},
            {'target_id': 'module_b', 'disposition': 'unresolved', 'reason': 'Release remains tentative.'},
            {'target_id': 'video', 'disposition': 'excluded', 'reason': 'Media outside this extraction goal.'},
        ])
        reader = Evolution(self.root)
        report = reader.get_extraction_coverage(assignment[0])
        self.assertEqual(report['coverage'], result['extraction_coverage'])
        self.assertEqual(report['coverage']['status'], 'gaps')
        self.assertEqual(report['coverage']['counts'], {'represented': 1, 'excluded': 1, 'unresolved': 1, 'omitted': 1})
        self.assertEqual(report['coverage']['targets'][0]['claim_id'], result['claim_ids'][0])
        self.assertEqual(report['coverage']['targets'][1]['disposition'], 'omitted')
        self.assertEqual(report['coverage']['outside_declared_scope'], 'not_assessed')
        self.assertEqual(report['source_check'], 'available')
        self.assertEqual(report['semantic_verification'], 'not_established')
        view = reader.query_domain(DOMAIN, subject=subject)
        self.assertEqual(len(view['matches']), 1)
        self.assertEqual(view['gaps'], [])
        self.core.withdraw_input(self.op(), source['source_id'], 'Withdraw fictional source', self.core.store.read()[0])
        withdrawn = reader.get_extraction_coverage(assignment[0])
        self.assertEqual(withdrawn['source_check'], 'unavailable')
        self.assertNotIn('targets', withdrawn['coverage'])

    def test_reviewed_range_repair_preserves_unchanged_calendar_evidence(self):
        source = self.source('2031 workshop cohort\nOptional session notes\n'
                             'Practice Dec 7 at 08:30 PST. Wait is 3–7 minutes.\nBring a notebook.')
        subject = self.entity('Birch Strategy winter class', source)
        assigned_fact = {**source, 'locator': 'lines 2-4'}
        context = self.line(source, 1)
        fact = self.line(source, 3)
        original = {'title': 'Practice', 'time': '08:30 PST', 'wait': '3–7 minutes'}
        assignment = self.assignment(assigned_fact, subject_entity=subject, context_sources=[context])
        result = self.submit(assignment, [self.claim(subject, 'session', original, assigned_fact,
                                                    claim_date={'month': 12, 'day': 7, 'year': 2031})])
        claim_id = result['claim_ids'][0]
        repair = self.operator.request_claim_repair(self.op(), claim_id, 'Represent the range with exact bounds.',
                                                    self.revision())['result']['work_id']
        attempt = self.worker.claim_evolution_work(self.op(), repair)['result']['attempt']
        replacement = {
            'subject': subject,
            'predicate': 'session',
            'value': {**original, 'wait': {'lower': 3, 'upper': 7, 'unit': 'minutes'}},
            'sources': [fact, context],
        }

        def propose(update):
            return self.worker.submit_evolution_result(self.op(), repair, attempt, {
                'action': 'replace', 'reason': 'Only the time range representation changes.',
                'replacement': {**replacement, **update},
            })['result']

        with self.assertRaisesRegex(ValueError, 'retain its supporting citations'):
            propose({'sources': [self.line(source, 4), context]})
        with self.assertRaisesRegex(ValueError, 'retain its supporting citations'):
            propose({'sources': [fact]})
        proposal = propose({})
        reviewer = Evolution(self.root, writable=True, worker_id='reviewer', repair_reviewer=True)
        review = proposal['next_work_id']
        review_attempt = reviewer.claim_evolution_work(self.op(), review)['result']['attempt']
        reviewer.submit_evolution_result(self.op(), review, review_attempt, {
            'decision': 'approve', 'reason': 'Both witnesses support the exact date and range.',
            'evidence': [fact, context],
        })
        view = self.operator.query_domain(DOMAIN, subject=subject)
        claim = next(row for row in view['matches'] + view['provisional'] if row['claim_id'] == claim_id)
        self.assertEqual(claim['version'], 2)
        self.assertEqual(claim['sources'], [fact, context])
        self.assertEqual(claim['date_evidence'], {'date': '2031-12-07', 'month': 12, 'day': 7, 'year': 2031,
                                                 'status': 'year_in_context', 'context_sources': [context]})
        self.assertEqual(claim['original_authors'], ['Fictional faculty'])
        self.assertEqual(claim['value'], replacement['value'])
