"""The invariant checker and the audit sample, on a fictional workspace built through the real tools.

Each planted violation is written into a copy of the stored state, as a bug, an older release or a hand edit
could leave it: the runtime itself refuses every one of them at write time. Every test runs three ways: on the
Git store; on the Git store's state put through the PostgreSQL reader's filter, as the PostgreSQL store returns
it (FilteredViewTests); and on a real PostgreSQL workspace when GIZMO_TEST_PG_DSN is set (PostgresInvariantTests).
"""
import contextlib
import copy
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import fixtures
import gizmo_core
import gizmo_invariants
import test_postgres_runtime
import test_standing_approval

OBSERVATION = 'Fictional finding about the reading room lamps'
DECISION = 'Fictional choice to keep the atlas on the lower shelf'
PROPOSAL = 'Fictional idea to label the returns cart'
WORDS = ('Tidal Atlas', 'Reading room', 'Your copy is ready', 'reading room lamps', 'lower shelf', 'returns cart',
         'Library desk', 'Fictional owner', 'Shelf B2', 'moved on')


class InvariantTests(test_standing_approval.Fixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        # Never the local root's real result file, whatever a test passes.
        folder = TemporaryDirectory(); self.addCleanup(folder.cleanup)
        self.result_file = Path(folder.name) / 'latest.json'
        guard = patch.object(gizmo_invariants, 'RESULT', self.result_file); guard.start(); self.addCleanup(guard.stop)
        self.approved = self.loan()
        self.approve(self.approved, {'shelf': 'Shelf B2'})
        self.ruled = self.agent.capture_claim(self.op(), 'library', 'Reading room', 'loan',
                                              test_standing_approval.VALUE, [self.source], self.rev())['result']['claim_id']
        self.rule_id = self.rule()
        self.move(self.ruled, self.rule_id)
        self.plain = self.agent.capture_claim(self.op(), 'library', 'Map room', 'loan', test_standing_approval.VALUE,
                                              [self.source], self.rev())['result']['claim_id']
        self.cited = self.note('The lamps flicker in the reading room.')
        self.ids = {}
        for kind, text, sources in (('observation', OBSERVATION, [self.cited['source_id']]),
                                    ('decision', DECISION, [self.source['source_id'], 'https://example.invalid/shelf']),
                                    ('improvement_proposal', PROPOSAL, ['external:fictional-ticket-1'])):
            call = {'observation': self.core.capture_observation, 'decision': self.core.record_decision,
                    'improvement_proposal': self.core.propose_improvement}[kind]
            extra = {'decided_by': 'Fictional team'} if kind == 'decision' else {}
            self.ids[kind] = call(f'op-2026-12-20-{kind[:4]}', 'library', 'Reading room', text, sources,
                                  self.core.discover()['revision'], **extra)['result']['source_id']

    def state(self):
        core, evolution, *self.extra = gizmo_invariants.load(self.root)
        return copy.deepcopy(core), copy.deepcopy(evolution), self.extra

    def result(self, core, evolution):
        return gizmo_invariants.check(core, evolution, *self.extra)

    def found(self, core, evolution):
        return [(v['invariant'], v['kind'], v['id'], v['reason']) for v in self.result(core, evolution)['details']]

    def observe(self, text, sources):
        saved = self.core.capture_observation(self.op(), 'library', 'Reading room', text, sources,
                                              self.core.discover()['revision'])
        return {'source_id': saved['result']['source_id'], 'revision': saved['revision'], 'locator': 'line 1'}

    def run_main(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = gizmo_invariants.main([*args, '--workspace', str(self.root)])
        return code, out.getvalue()

    def test_a_clean_workspace_has_no_violations_and_exits_zero(self):
        code, out = self.run_main('check', '--save')
        saved = json.loads(self.result_file.read_text())
        result = json.loads(out)
        self.assertEqual((code, result['violations'], result['details']), (0, 0, []))
        self.assertEqual(result['by_invariant'], dict.fromkeys(gizmo_invariants.INVARIANTS, 0))
        self.assertEqual((result['checked']['records'], result['checked']['claims'],
                          result['checked']['standing_applications']), (3, 3, 1))
        self.assertEqual((saved['violations'], set(saved) - set(result)), (0, {'checked_at'}))

    def test_a_record_or_claim_without_a_resolving_source(self):
        core, evolution, _ = self.state()
        core['events'][self.ids['observation']]['sources'] = []
        core['events'][self.ids['decision']]['sources'] = ['inp-not-saved-here', 'not a reference']
        latest = evolution['claims'][self.plain]['versions'][-1]
        latest['sources'] = [{**latest['sources'][0], 'source_id': 'inp-not-saved-here'}]
        self.assertEqual(sorted(self.found(core, evolution)), sorted([
            ('cited_source_resolves', 'observation', self.ids['observation'], 'no_sources'),
            ('cited_source_resolves', 'decision', self.ids['decision'], 'no_source_resolves'),
            ('cited_source_resolves', 'claim', self.plain, 'no_source_resolves')]))

    def test_a_record_resting_only_on_withdrawn_sources(self):
        # A real withdrawal leaves the records that cite the input in place and lists them as dependents.
        self.withdraw(self.cited)
        core, evolution, _ = self.state()
        self.assertEqual(self.found(core, evolution),
                         [('not_only_withdrawn', 'observation', self.ids['observation'], 'only_withdrawn')])
        # A claim whose evidence is withdrawn is withheld from reads, which is the runtime's own enforcement.
        self.withdraw(self.source)
        core, evolution, _ = self.state()
        result = self.result(core, evolution)
        self.assertEqual((result['withheld_claims'], result['by_invariant']['cited_source_resolves']), (3, 0))
        # The decision also cites a URL, so it still rests on something.
        self.assertEqual(result['by_invariant']['not_only_withdrawn'], 1)

    def test_a_claim_citing_a_record_whose_input_was_withdrawn_is_withheld_not_a_violation(self):
        note = self.note('The atlas stand wobbles.')
        observed = self.observe('Fictional finding about the atlas stand', [note['source_id']])
        decided = self.core.record_decision(self.op(), 'library', 'Reading room', 'Fictional choice about the stand',
                                            [observed['source_id']], self.core.discover()['revision'],
                                            decided_by='Fictional team')['result']['source_id']
        claim = self.agent.capture_claim(self.op(), 'library', 'Atlas stand', 'loan', test_standing_approval.VALUE,
                                         [observed], self.rev())['result']['claim_id']
        code, out = self.run_main('check')
        self.assertEqual((code, json.loads(out)['withheld_claims']), (0, 0))
        self.withdraw(note)
        code, out = self.run_main('check')
        result = json.loads(out)
        # The observation rests only on the withdrawn note, and the decision only on that observation.
        self.assertEqual(sorted((v['invariant'], v['id']) for v in result['details']),
                         sorted([('not_only_withdrawn', observed['source_id']), ('not_only_withdrawn', decided)]))
        self.assertNotIn(claim, out)
        self.assertEqual((code, result['checked']['records'], result['withheld_records'], result['withheld_claims']),
                         (1, 5, 2, 1))

    def test_a_record_citing_a_task_resolves(self):
        revision = self.core.discover()['revision']
        task = self.core.capture_task(self.op(), self.cited['source_id'], self.cited['revision'], 'Fictional lamp check',
                                      revision)['result']['task_id']
        self.observe('Fictional finding about the lamp check', [task])
        code, out = self.run_main('check')
        self.assertEqual((code, json.loads(out)['checked']['records']), (0, 4))

    def seed_domain_files(self):
        """The fictional inventory and recipe files of fixtures.synthetic_workspace, written through the store."""
        with TemporaryDirectory() as folder, patch.object(fixtures, '_git'), patch.object(fixtures, '_commit'):
            seeded = fixtures.synthetic_workspace(Path(folder), 'fixture')
            files = {str(path.relative_to(seeded)): path.read_bytes() for path in sorted(seeded.rglob('*'))
                     if path.is_file() and path.name != '.gizmo-workspace'}

        def apply(state, revision):
            for path, raw in files.items():
                state.write_bytes(path, raw)
            return {'files': len(files)}
        self.core.store.transact(self.op(), {'tool': 'fixture_seed'}, self.core.discover()['revision'], apply)

    def every_kind_of_reference(self, include_dependents):
        """For every kind of reference a record can cite, a record citing only that, then the input withdrawn.

        Returns {kind: (invariant reported, withheld)} for each citing record, and the same for two claims.
        """
        self.seed_domain_files()
        note = self.note('The globe stand creaks.')
        observed = self.observe('Fictional finding about the globe stand', [note['source_id']])
        task = self.core.capture_task(self.op(), note['source_id'], note['revision'], 'Fictional stand check',
                                      self.core.discover()['revision'])['result']['task_id']
        cited = {'input': note['source_id'], 'record': observed['source_id'], 'task': task,
                 'inventory_item': 'cup', 'inventory_location': 'shelf-a', 'recipe': 'soup@r1',
                 'url': 'https://example.invalid/globe', 'external': 'external:fictional-ticket-2'}
        records = {kind: self.observe(f'Fictional finding citing a {kind}', [source])['source_id']
                   for kind, source in cited.items()}
        records['observation_of_the_input'] = observed['source_id']
        claims = {kind: self.agent.capture_claim(self.op(), 'library', f'Globe {kind}', 'loan',
                                                 test_standing_approval.VALUE, [binding], self.rev())['result']['claim_id']
                  for kind, binding in (('input', note), ('record', observed))}
        code, out = self.run_main('check')
        self.assertEqual((code, json.loads(out)['violations']), (0, 0))
        self.core.withdraw_input(self.op(), note['source_id'], 'Fictional withdrawal', self.core.discover()['revision'],
                                 include_dependents=include_dependents)
        core, evolution, _ = self.state()
        result, sources = self.result(core, evolution), gizmo_invariants.Sources(core, *self.extra)
        reported = {v['id']: v['invariant'] for v in result['details']}
        self.assertEqual(len(reported), len(result['details']))
        outcome = {kind: (reported.get(record), record in sources.withheld) for kind, record in records.items()
                   if record in core['events']}
        outcome.update({'claim_' + kind: (reported.get(claim), sources.claim(
            evolution['claims'][claim]['versions'][-1]['sources'][0]) != 'live') for kind, claim in claims.items()})
        self.assertEqual(set(reported) - set(records.values()), set())  # nothing else in the workspace is reported
        return outcome

    def test_every_kind_of_reference_after_its_input_is_withdrawn(self):
        only = ('not_only_withdrawn', True)
        self.assertEqual(self.every_kind_of_reference(include_dependents=False), {
            'input': only, 'record': only, 'task': only, 'observation_of_the_input': only,
            'inventory_item': (None, False), 'inventory_location': (None, False), 'recipe': (None, False),
            'url': (None, False), 'external': (None, False),
            'claim_input': (None, True), 'claim_record': (None, True)})

    def test_every_kind_of_reference_after_its_input_and_dependents_are_withdrawn(self):
        only = ('not_only_withdrawn', True)
        # The records citing the input and the task go with it; what cites them is left resting on tombstones.
        self.assertEqual(self.every_kind_of_reference(include_dependents=True), {
            'record': only, 'task': only,
            'inventory_item': (None, False), 'inventory_location': (None, False), 'recipe': (None, False),
            'url': (None, False), 'external': (None, False),
            'claim_input': (None, True), 'claim_record': (None, True)})

    def test_standing_evidence_on_a_withheld_record_is_not_missing(self):
        core, evolution, _ = self.state()
        version = evolution['claims'][self.ruled]['versions'][-1]
        evidence = version['standing_rule']['evidence']['notice']['source_id']
        # A record citing the evidence is withheld when the evidence is denied; the evidence itself still resolves.
        result = gizmo_invariants.check(core, evolution, self.extra[0], {evidence})
        self.assertEqual((result['violations'], result['withheld_claims']), (0, 1))

    def test_an_approved_value_replaced_or_retired_at_a_lower_level(self):
        core, evolution, _ = self.state()
        row = evolution['claims'][self.approved]
        lowered = {**copy.deepcopy(row['versions'][-1]), 'version': row['versions'][-1]['version'] + 1,
                   'approval': 'none', 'protected': False, 'value': {**row['versions'][-1]['value'], 'shelf': 'C3'}}
        row['versions'].append(lowered)
        ruled = evolution['claims'].pop(self.ruled)
        ruled['retired'] = {'change_id': 'chg-fictional', 'recorded_at': '2026-12-21T00:00:00+00:00', 'replaced_by': []}
        evolution.setdefault('retired_claims', {})[self.ruled] = ruled
        evolution.setdefault('claim_changes', {})['chg-fictional'] = {
            'change_id': 'chg-fictional', 'action': 'retire', 'claims': [self.ruled], 'approval': 'none',
            'recorded_at': '2026-12-21T00:00:00+00:00'}
        self.assertEqual(self.found(core, evolution), [
            ('approval_not_lowered', 'claim', self.approved, 'explicit_to_none'),
            ('approval_not_lowered', 'claim_change', 'chg-fictional', 'retired_standing_with_none')])

    def test_a_standing_change_without_a_rule_in_force_or_its_evidence(self):
        core, evolution, _ = self.state()
        version = evolution['claims'][self.ruled]['versions'][-1]
        evolution['standing_rules'][self.rule_id]['recorded_at'] = '2999-01-01T00:00:00+00:00'
        self.assertEqual(self.found(core, evolution),
                         [('standing_rule_applied', 'claim', self.ruled, 'rule_not_in_force')])
        core, evolution, _ = self.state()
        version = evolution['claims'][self.ruled]['versions'][-1]
        version['standing_rule']['evidence'] = {'other': version['standing_rule']['evidence']['notice']}
        self.assertEqual(self.found(core, evolution),
                         [('standing_rule_applied', 'claim', self.ruled, 'evidence_not_as_required')])
        core, evolution, _ = self.state()
        version = evolution['claims'][self.ruled]['versions'][-1]
        core['inputs'][version['standing_rule']['evidence']['notice']['source_id']]['author'] = 'Someone else'
        self.assertEqual(self.found(core, evolution),
                         [('standing_rule_applied', 'claim', self.ruled, 'evidence_wrong_type')])
        core, evolution, _ = self.state()
        evolution['claims'][self.ruled]['versions'][-1]['standing_rule']['rule_id'] = 'sr-not-here'
        self.assertEqual(self.found(core, evolution), [('standing_rule_applied', 'claim', self.ruled, 'unknown_rule')])
        core, evolution, _ = self.state()
        del evolution['claims'][self.ruled]['versions'][-1]['standing_rule']
        self.assertEqual(self.found(core, evolution), [('standing_rule_applied', 'claim', self.ruled, 'no_rule_named')])
        core, evolution, _ = self.state()
        version = evolution['claims'][self.ruled]['versions'][-1]
        notice = version['standing_rule']['evidence']['notice']
        version['sources'] = [b for b in version['sources'] if b != notice]
        self.assertIn(('standing_rule_applied', 'claim', self.ruled, 'evidence_not_in_sources'), self.found(core, evolution))
        core, evolution, _ = self.state()
        version = evolution['claims'][self.ruled]['versions'][-1]
        missing = {**version['standing_rule']['evidence']['notice'], 'source_id': 'inp-not-saved-here'}
        version['sources'] = [missing if b == version['standing_rule']['evidence']['notice'] else b for b in version['sources']]
        version['standing_rule']['evidence']['notice'] = missing
        self.assertIn(('standing_rule_applied', 'claim', self.ruled, 'evidence_missing'), self.found(core, evolution))
        core, evolution, _ = self.state()
        version = evolution['claims'][self.ruled]['versions'][-1]
        words = {**version['standing_rule']['evidence']['notice'],
                 'source_id': evolution['standing_rules'][self.rule_id]['approval_sources'][0]['source_id']}
        version['sources'] = [words if b == version['standing_rule']['evidence']['notice'] else b for b in version['sources']]
        version['standing_rule']['evidence']['notice'] = words
        self.assertIn(('standing_rule_applied', 'claim', self.ruled, 'evidence_is_rule_approval'), self.found(core, evolution))

    def test_only_an_explicit_relabel_may_lower_and_copies_are_not_rule_applications(self):
        core, evolution, _ = self.state()
        row = evolution['claims'][self.approved]
        relabel = {**copy.deepcopy(row['versions'][-1]), 'version': row['versions'][-1]['version'] + 1,
                   'approval': 'none', 'protected': False, 'capture_method': 'relabel', 'change_id': 'chg-relabel'}
        row['versions'].append(relabel)
        evolution.setdefault('claim_changes', {})['chg-relabel'] = {
            'change_id': 'chg-relabel', 'action': 'relabel', 'claims': [self.approved], 'approval': 'explicit',
            'recorded_at': '2026-12-21T00:00:00+00:00'}
        # An undo copies an earlier standing version's approval; it applies no rule of its own.
        ruled = evolution['claims'][self.ruled]
        ruled['versions'].append({**copy.deepcopy(ruled['versions'][-1]), 'version': ruled['versions'][-1]['version'] + 1,
                                  'capture_method': 'undo', 'undo_of': 'chg-earlier', 'standing_rule': None})
        evolution['claim_changes']['chg-undo'] = {'change_id': 'chg-undo', 'action': 'undo', 'undoes': 'chg-earlier',
                                                  'approval': 'standing', 'recorded_at': '2026-12-21T00:00:00+00:00'}
        self.assertEqual(self.found(core, evolution), [])
        evolution['claim_changes']['chg-relabel']['approval'] = 'standing'
        self.assertEqual(self.found(core, evolution),
                         [('approval_not_lowered', 'claim', self.approved, 'explicit_to_none')])

    def test_check_exits_non_zero_on_a_violation(self):
        self.withdraw(self.cited)
        code, out = self.run_main('check')
        self.assertEqual((code, json.loads(out)['by_invariant']['not_only_withdrawn']), (1, 1))

    def test_the_sample_is_deterministic_for_a_seed(self):
        first = json.loads(self.run_main('sample', '--count', '3', '--seed', '7', '--since', '2026-01-01')[1])
        again = json.loads(self.run_main('sample', '--count', '3', '--seed', '7', '--since', '2026-01-01')[1])
        self.assertEqual(first, again)
        self.assertEqual(first['count'], 3)
        # The agent's own changes only: claim versions at level none and Core records, never the owner's or a rule's.
        self.assertEqual(set(first['by_kind']), {'claim_version', 'observation', 'decision', 'improvement_proposal'})
        self.assertEqual(first['by_kind']['claim_version'], 3)
        core, evolution, _ = self.state()
        population = gizmo_invariants.candidates(core, evolution, '2026-01-01')
        self.assertEqual({r['id'] for r in population if r['kind'] == 'claim_version'},
                         {self.approved, self.ruled, self.plain})
        everything = gizmo_invariants.sample(core, evolution, 100, 7, '2026-01-01')
        self.assertEqual(everything['count'], everything['population'])
        self.assertEqual(gizmo_invariants.sample(core, evolution, 5, 1, '2999-01-01')['population'], 0)
        # Claim changes at the agent's level are sampled, the owner's are not; nor is a decision the owner approved.
        for change_id, approval in (('chg-agent', 'none'), ('chg-owner', 'explicit')):
            evolution.setdefault('claim_changes', {})[change_id] = {
                'change_id': change_id, 'action': 'retire', 'claims': [self.plain], 'approval': approval,
                'recorded_at': '2026-12-21T00:00:00+00:00'}
        core['events'][self.ids['decision']]['approval'] = 'explicit'
        population = gizmo_invariants.candidates(core, evolution, '2026-01-01')
        self.assertEqual([(r['id'], r['domain']) for r in population if r['kind'] == 'claim_change'],
                         [('chg-agent', 'library')])
        self.assertNotIn(self.ids['decision'], {r['id'] for r in population})
        self.assertNotEqual([gizmo_invariants.sample(core, evolution, 2, seed, '2026-01-01')['sample'] for seed in range(6)],
                            [first['sample'][:2]] * 6)

    def test_output_carries_no_record_text(self):
        self.withdraw(self.cited)
        core, evolution, _ = self.state()
        core['events'][self.ids['decision']]['sources'] = []
        evolution['claims'][self.ruled]['versions'][-1]['standing_rule']['rule_id'] = 'sr-not-here'
        outputs = [json.dumps(self.result(core, evolution)),
                   json.dumps(gizmo_invariants.sample(core, evolution, 100, 3, '2026-01-01')),
                   self.run_main('check')[1]]
        texts = (OBSERVATION, DECISION, PROPOSAL, *WORDS, self.root.name)
        for output in outputs:
            for text in texts:
                self.assertNotIn(text, output)



class ReportSectionTests(unittest.TestCase):
    def test_the_weekly_report_shows_the_latest_check_only_when_saved(self):
        import gizmo_report
        with TemporaryDirectory() as folder, patch.object(gizmo_invariants, 'RESULT', Path(folder) / 'unused.json'):
            root = Path(folder)
            self.assertIsNone(gizmo_report.invariants(root))
            self.assertEqual(gizmo_report.invariants_text(None), [])
            result = {'violations': 2, 'by_invariant': {**dict.fromkeys(gizmo_invariants.INVARIANTS, 0),
                                                        'not_only_withdrawn': 2}, 'details': [{'id': 'obs-1'}]}
            gizmo_invariants.save(result, root / 'invariants' / 'latest.json')
            shown = gizmo_report.invariants(root)
            self.assertEqual((shown['violations'], set(shown)), (2, {'checked_at', 'violations', 'by_invariant'}))
            text = '\n'.join(gizmo_report.invariants_text(shown))
            self.assertIn('## Invariants: 2 violations', text)
            self.assertIn("'not_only_withdrawn': 2", text)
            self.assertNotIn('obs-1', text)


class FilteredViewTests(InvariantTests):
    """Every check on the state the PostgreSQL reader store returns: Core through PostgresStore._filter.

    The checker then gets the reader's filtered view from store.read() and the stored rows separately, as it does
    on PostgreSQL. Results must match the Git store's.
    """
    deny = frozenset()  # sources denied to the reader by role, with no withdrawal

    def setUp(self):
        super().setUp()
        postgres_store = gizmo_core.load('postgres_store')

        def core(backend, workspace):
            revision, stored = backend.open_store(workspace, role='reader').read()
            denied = set(stored.get('withdrawn_inputs', {})) | set(stored.get('withdrawn_records', {})) | self.deny
            return revision, postgres_store.PostgresStore._filter(None, stored, denied), dict(stored), denied
        guard = patch.object(gizmo_invariants, '_core', core); guard.start(); self.addCleanup(guard.stop)

    def test_the_reader_filter_hides_what_the_checker_must_still_see(self):
        self.withdraw(self.cited)
        postgres_store = gizmo_core.load('postgres_store')
        revision, stored = gizmo_core.load('backend').open_store(self.root, role='reader').read()
        filtered = postgres_store.PostgresStore._filter(None, stored, {self.cited['source_id']})
        self.assertNotIn(self.ids['observation'], filtered['events'])  # what a check of the reader's view would miss
        self.assertEqual(self.found(*self.state()[:2]),
                         [('not_only_withdrawn', 'observation', self.ids['observation'], 'only_withdrawn')])

    def test_a_source_denied_to_the_reader_without_a_withdrawal_is_withheld_not_a_violation(self):
        self.deny = frozenset({self.cited['source_id']})
        code, out = self.run_main('check')
        result = json.loads(out)
        self.assertEqual((code, result['violations'], result['withheld_records']), (0, 0, 1))


class PostgresInvariantTests(test_postgres_runtime.PostgreSQLFixture, InvariantTests):
    """Every check on a real PostgreSQL workspace, read through the reader connection."""

    def test_the_workspace_is_postgresql_and_its_reader_view_is_filtered(self):
        backend = gizmo_core.load('backend')
        self.assertTrue(backend.is_postgres(self.root))
        self.withdraw(self.cited)
        self.assertNotIn(self.ids['observation'], backend.open_store(self.root, role='reader').read()[1]['events'])
        self.assertEqual(self.found(*self.state()[:2]),
                         [('not_only_withdrawn', 'observation', self.ids['observation'], 'only_withdrawn')])


if __name__ == '__main__':
    unittest.main()
