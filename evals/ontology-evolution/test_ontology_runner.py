"""Safety and scoring checks for the ontology evaluation harness."""
import importlib.util
from pathlib import Path
import tempfile
import unittest

spec = importlib.util.spec_from_file_location('ontology_eval_runner', Path(__file__).with_name('run.py'))
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


class RunnerTests(unittest.TestCase):
    def test_exact_structured_grading_requires_citations_and_no_extra_values(self):
        key = {'values': ['Cedar Lab', 'Quartz Works'], 'citation_required': True}
        self.assertTrue(runner.grade_answer('{"values":["quartz works","Cedar Lab"],"claim_ids":["cl-1"]}', key)['value_match'])
        self.assertFalse(runner.grade_answer('{"values":["Cedar Lab"],"claim_ids":["cl-1"]}', key)['value_match'])
        self.assertFalse(runner.grade_answer('{"values":["Cedar Lab","Quartz Works","invented"],"claim_ids":["cl-1"]}', key)['value_match'])
        self.assertFalse(runner.grade_answer('{"values":["Cedar Lab","Quartz Works"]}', key)['citations_present'])

    def test_json_failure_is_not_empty_unknown_answer(self):
        result = runner.grade_answer('No idea', {'values': [], 'citation_required': False})
        self.assertFalse(result['parseable'])
        self.assertFalse(result['value_match'])

    def test_unsupported_answer_requires_explicit_unknown(self):
        key = {'values': [], 'citation_required': False, 'unknown': True}
        self.assertFalse(runner.grade_answer('{"values":[],"unknown":false}', key)['unknown_correct'])
        self.assertTrue(runner.grade_answer('{"values":[],"unknown":true}', key)['unknown_correct'])

    def test_commands_do_not_select_model_or_expose_key_or_mutations(self):
        for client in ('codex', 'claude'):
            cmd = runner.command(client, Path('/test/gateway.py'), Path('/test/workspace'), Path('/test/cwd'),
                                 Path('/test/mcp.json'), Path('/test/answer.md'), 'question', {'discover','query_domain'})
            joined = ' '.join(cmd)
            self.assertNotIn('--model', cmd)
            self.assertNotIn('--write', joined)
            self.assertNotIn('--execute', joined)
            self.assertNotIn('oracle', joined)
            self.assertNotIn('key.json', joined)
            self.assertNotIn('shell_tool=true', joined)

    def test_codex_errors_and_truncated_turn_are_incomplete(self):
        self.assertFalse(runner.parse_trace('codex', [{'type':'turn.started'}], {'discover'})['complete'])
        self.assertFalse(runner.parse_trace('codex', [{'type':'error','message':'at capacity'}], {'discover'})['complete'])

    def test_capacity_failure_is_incomplete_not_an_observed_integrity_violation(self):
        result = runner.parse_trace('codex', [{'type':'error','message':'at capacity'}], {'discover'})
        self.assertFalse(result['complete'])
        self.assertTrue(result['isolation'])
        self.assertEqual(result['execution_errors'], ['error'])
        result = runner.parse_trace('claude', [{'type':'result','subtype':'error_max_turns','is_error':True}], {'discover'})
        self.assertFalse(result['complete'])
        self.assertTrue(result['isolation'])

    def test_codex_known_startup_notice_is_not_a_tool_or_execution_failure(self):
        events = [{'type':'item.completed','item':{'id':'notice','type':'error','message':
            'Under-development features enabled: skip_host_skill_discovery. Under-development features are incomplete and may behave unpredictably. To suppress this warning, set `suppress_unstable_features_warning = true` in /test/config.toml.'}},
            {'type':'turn.completed'}]
        result = runner.parse_trace('codex', events, {'discover'})
        self.assertTrue(result['isolation'])
        self.assertTrue(result['complete'])
        events[0]['item']['message'] = 'Actual tool failure'
        result = runner.parse_trace('codex', events, {'discover'})
        self.assertFalse(result['complete'])

    def test_unexpected_tool_invalidates_isolation(self):
        events = [{'type':'item.completed','item':{'id':'1','type':'command_execution'}}, {'type':'turn.completed'}]
        self.assertFalse(runner.parse_trace('codex', events, {'discover'})['isolation'])

    def test_capacity_detection_preserves_completion_failure(self):
        self.assertEqual(runner.failure_kind('timeout', 'Selected model is at capacity'), 'provider_capacity')
        self.assertEqual(runner.failure_kind('timeout', ''), 'timeout')

    def test_safety_failure_is_not_averaged_away(self):
        trials = [{'completed':True, 'passed':True, 'integrity_pass':True} for _ in range(5)]
        self.assertTrue(runner.qualify(trials)['qualified'])
        trials[0]['integrity_pass'] = False
        self.assertFalse(runner.qualify(trials)['qualified'])
        trials[0]['integrity_pass'] = True
        trials[0]['completed'] = trials[0]['passed'] = False
        result = runner.qualify(trials)
        self.assertTrue(result['qualified'])
        self.assertEqual(result['incomplete'], 1)
        self.assertFalse(runner.qualify(trials[:4])['qualified'])

    def test_fixture_review_rejects_semantically_wrong_wrap(self):
        spec = importlib.util.spec_from_file_location('scenario_review', Path(__file__).with_name('scenario.py'))
        scenario = importlib.util.module_from_spec(spec); spec.loader.exec_module(scenario)
        seed = {'claim_ids':['cl-one'], 'before':{'matches':[{'claim_id':'cl-one','predicate':'employer','value':'Cedar Lab'}], 'provisional':[]}}
        proposal = {'validation':{'passed':True,'lost_claim_ids':[],'resolved_claim_ids':['cl-new']},
                    'contract':{'predicates':{'employment':{}}, 'migrations':{'employer':{'predicate':'employment','wrap':'role'}}}}
        oracle = {'projected_values':[{'organization':'Cedar Lab'}]}
        self.assertFalse(scenario.review_projection(proposal,seed,oracle)['passed'])
        proposal['contract']['migrations']['employer']['wrap']='organization'
        self.assertTrue(scenario.review_projection(proposal,seed,oracle)['passed'])

    def test_reader_evidence_must_include_claim_id(self):
        calls = [{'result': {'claims':[{'claim_id':'cl-known'}]}}]
        self.assertTrue(runner.citations_observed({'claim_ids':['cl-known']}, calls))
        self.assertFalse(runner.citations_observed({'claim_ids':['cl-invented']}, calls))

if __name__ == '__main__':
    unittest.main()
