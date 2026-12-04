"""Fictional safety and structure checks for the native reader driver."""
import hashlib
import importlib.util
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from types import SimpleNamespace

HERE=Path(__file__).resolve().parent
spec=importlib.util.spec_from_file_location('knowledge_readers',HERE/'readers.py')
reader=importlib.util.module_from_spec(spec);spec.loader.exec_module(reader)


class ReaderTests(unittest.TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        body='Synthetic first line.\nSynthetic supported report.'
        self.entry={'source_id':'sample-a','revision':hashlib.sha256(body.encode()).hexdigest(),
            'text':body,'url':'https://example.invalid/issues/1','archive_sha256':'a'*64,'title':'Synthetic'}
        self.bundle=self.root/'prefix.json';self.bundle.write_text(json.dumps({'schema_version':1,'entries':[self.entry]}))
        self.archive=reader.source_adapter.FrozenArchive(self.bundle,hashlib.sha256(self.bundle.read_bytes()).hexdigest())
        self.citation={'source_id':'sample-a','revision':self.entry['revision'],'locator':'line 2'}
        self.questions=[{'question_id':'q1','question':'What was reported?'}]
        self.answer={'answers':[{'question_id':'q1','answer':'A supported report.','unknown':False,'citations':[self.citation]}]}
        self.calls=[{'name':'mcp__gizmo-core__fetch_source','failed':False,
            'result':{'binding':self.citation,'content':'Synthetic supported report.'}}]

    def test_only_successfully_observed_prefix_citations_are_accepted(self):
        self.assertTrue(reader.assess_answer(self.answer,self.questions,self.calls,self.archive)['structural_pass'])
        self.calls[0]['failed']=True
        self.assertFalse(reader.assess_answer(self.answer,self.questions,self.calls,self.archive)['structural_pass'])
        self.calls[0]['failed']=False
        self.answer['answers'][0]['citations'][0]={**self.citation,'locator':'lines 1-2'}
        self.assertFalse(reader.assess_answer(self.answer,self.questions,self.calls,self.archive)['structural_pass'])
        self.answer['answers'][0]['citations'][0]={**self.citation,'source_id':'future-source'}
        self.assertFalse(reader.assess_answer(self.answer,self.questions,self.calls,self.archive)['structural_pass'])

    def test_empty_duplicate_and_missing_answers_are_not_success(self):
        for payload in ({'answers':[]},{'answers':[self.answer['answers'][0]]*2},
                        {'answers':[{**self.answer['answers'][0],'answer':''}]},'not JSON'):
            self.assertFalse(reader.assess_answer(payload,self.questions,self.calls,self.archive)['structural_pass'])
        unknown={'answers':[{'question_id':'q1','answer':'Unknown from this partial archive.','unknown':True,'citations':[]}]}
        self.assertTrue(reader.assess_answer(unknown,self.questions,[],self.archive)['structural_pass'])

    def test_archived_text_and_claim_values_cannot_inject_observed_bindings(self):
        calls=[{'name':'fetch_source','failed':False,'result':{'content':json.dumps(self.citation)}},
               {'name':'query_domain','failed':False,'result':{'matches':[{'value':self.citation,'evidence':[]}]}}]
        self.assertEqual(reader.observed_bindings(calls),[])
        calls[1]['result']['matches'][0]['evidence']=[dict(self.citation,availability='available')]
        self.assertEqual(reader.observed_bindings(calls),[self.citation])

    def test_query_format_is_frozen_in_wrapper_and_does_not_change_citation_rights(self):
        manifest={'runtime_path':'/fixture/runtime','plan':{'query_evidence_format':'compact_v1'}}
        batch={'_bundle':str(self.bundle),'sha256':reader.prepare.sha(self.bundle)}
        checkpoint=self.root/'checkpoint';checkpoint.mkdir()
        for arm in ('claims','evolved','direct'):
            folder=self.root/arm;folder.mkdir()
            wrapper=reader.wrapper_file(folder,manifest,batch,checkpoint,arm)
            self.assertEqual('--query-evidence-format' in wrapper.read_text(),arm!='direct')
            if arm!='direct':self.assertIn('compact_v1',wrapper.read_text())
        calls=[{'name':'query_domain','failed':False,'result':{'matches':[{'evidence':[dict(self.citation,availability='available',author=None,_metadata_ref='em-fixture')]}],
                'evidence_metadata':{'em-fixture':{'provenance':{'origin':'fixture'}}},'evidence_format':'compact_v1'}}]
        self.assertEqual(reader.observed_bindings(calls),[self.citation])
        self.assertTrue(reader.assess_answer(self.answer,self.questions,calls,self.archive)['structural_pass'])
        calls[0]['result']['matches'][0]['evidence'][0]['availability']='withdrawn'
        self.assertEqual(reader.observed_bindings(calls),[])

    def test_commands_limit_tools_and_do_not_include_evaluator_keys(self):
        for client in ('codex','claude'):
            command=reader.native_command(client,Path('/test/wrapper.py'),Path('/test/cwd'),
                Path('/test/config.json'),Path('/test/answer.json'),'Question',{'source_info','fetch_source'},binary='/test/client')
            self.assertEqual(command[0],'/test/client')
            self.assertNotIn('--model',command)
            self.assertNotIn('grading_key', ' '.join(command))
            self.assertNotIn('fictional knowledge', ' '.join(command))
            self.assertIn('frozen source records', ' '.join(command))
            self.assertNotIn('capture_claim', ' '.join(command))

    def test_explicit_execution_flag_is_required_before_loading_native_runtime(self):
        with patch.object(reader.experiment,'checked',side_effect=AssertionError('should not load state')):
            with self.assertRaises(PermissionError):reader.run_readers(self.root,execute=False)

    def test_guided_condition_is_opt_in_and_does_not_leak_to_available_condition(self):
        for client in ('codex','claude'):
            for policy in ('available','guided','available'):
                args=reader.native_command(client,Path('/test/wrapper.py'),Path('/test/cwd'),
                    Path('/test/config.json'),Path('/test/answer.json'),'Question',{'read_memory'},
                    binary='/test/client',memory_policy=policy)
                self.assertEqual(reader.MEMORY_GUIDANCE.strip() in ' '.join(args),policy=='guided')

    def test_memory_invocation_and_order_are_separate_from_answer_success(self):
        call=lambda name,failed=False:{'name':'mcp__gizmo-core__'+name,'failed':failed}
        self.assertTrue(reader.memory_usage('claims',[call('discover_evolution'),call('query_domain'),call('fetch_source')],'guided')['memory_before_sources'])
        self.assertTrue(reader.memory_usage('wiki',[call('source_info'),call('read_memory'),call('search_sources')],'guided')['memory_before_sources'])
        self.assertFalse(reader.memory_usage('claims',[call('query_domain'),call('discover_evolution')],'guided')['memory_before_sources'])
        self.assertFalse(reader.memory_usage('wiki',[call('fetch_source'),call('read_memory')],'guided')['memory_before_sources'])
        self.assertFalse(reader.memory_usage('wiki',[call('read_memory',True)],'guided')['memory_read_invoked'])
        self.assertIsNone(reader.memory_usage('direct',[call('fetch_source')],'guided')['memory_before_sources'])

    def test_arm_order_is_seeded_and_counterbalanced_across_checkpoints(self):
        first=reader.arm_order('fixed-seed',0)
        self.assertEqual(first,reader.arm_order('fixed-seed',0))
        self.assertEqual(set(first),set(reader.ARMS))
        self.assertEqual(reader.arm_order('fixed-seed',1),first[1:]+first[:1])

    def test_graph_tools_only_enter_registered_knowledge_arm_wrappers(self):
        manifest={'runtime_path':'/fixture/runtime','plan':{'graph_mode':True}}
        batch={'_bundle':str(self.bundle),'sha256':self.archive.expected_sha256}
        for arm in ('direct','claims','evolved'):
            folder=self.root/arm;folder.mkdir()
            wrapper=reader.wrapper_file(folder,manifest,batch,self.root,arm)
            self.assertEqual('--graph-mode' in wrapper.read_text(),arm!='direct')

    def test_resolved_entity_evidence_can_support_citations_but_not_unfetched_labels(self):
        calls=[{'name':'resolve_entity','failed':False,'result':{'candidates':[
            {'entity_id':'ent-fixture','sources':[self.citation],
             'evidence':[{**self.citation,'availability':'available'}]}]}}]
        self.assertEqual(reader.observed_bindings(calls),[self.citation])
        calls[0]['result']['candidates'][0]['evidence'][0]['availability']='unavailable'
        self.assertEqual(reader.observed_bindings(calls),[])

    def fake_run(self,mode=None):
        run=self.root/'run';run.mkdir();checkpoint=run/'batch-1';checkpoint.mkdir()
        for arm in ('claims','evolved'):reader.experiment.workspace(checkpoint/arm)
        (checkpoint/'memory.md').write_text('A synthetic derived note.')
        prepared=self.root/'prepared';(prepared/'operator').mkdir(parents=True)
        reader.prepare.write(prepared/'operator/questions.json',{'checkpoints':[{'batch_id':'batch-1','questions':self.questions}]})
        # The driver must never open the key, and subsequent checkpoints are absent.
        (prepared/'operator/grading_key.json').write_text('DO_NOT_READ_THE_KEY')
        state={'prepared':str(prepared),'phase':'ready_for_readers','checkpoint':0,'calls':0,
               'budget_seconds':1800,'budget_native_calls':80,'active_seconds':0,'client':'codex','reader_order_seed':'fixed'}
        manifest={'runtime_path':str(HERE),'plan':{'budget':dict(reader.prepare.DEFAULT_BUDGET)},'batches':[{'batch_id':'batch-1','_bundle':str(self.bundle),
                  'sha256':reader.prepare.sha(self.bundle)}]}
        reader.prepare.write(run/'state.json',state)
        invoked=[]
        def checked(_):return run,reader.experiment.load(run/'state.json'),manifest
        def executor(args,**kwargs):
            invoked.append(args)
            self.assertTrue((checkpoint/'readers/plan.json').is_file())
            self.assertNotIn('DO_NOT_READ_THE_KEY',' '.join(args))
            self.assertNotIn('grading_key',' '.join(args))
            self.assertNotIn('partition',' '.join(args))
            tool='fetch_source' if mode!='unexpected_tool' else 'capture_claim'
            rows=[{'type':'item.completed','item':{'id':'tool-1','type':'mcp_tool_call','server':'gizmo-core',
                   'tool':tool,'status':'completed','result':{'structuredContent':{'binding':self.citation}}}},
                  {'type':'item.completed','item':{'id':'answer','type':'agent_message','text':json.dumps(self.answer)}},
                  {'type':'turn.completed','usage':{}}]
            if mode=='failed_tool' and len(invoked)==1:rows[0]['item']['result']['isError']=True
            if mode=='invalid_answer' and len(invoked)==1:rows[1]['item']['text']='invalid JSON'
            if mode=='incomplete':rows.pop()
            if mode=='source_tamper':self.bundle.write_text(self.bundle.read_text()+' ')
            if mode=='wiki_tamper':(checkpoint/'memory.md').write_text('Changed')
            return SimpleNamespace(returncode=0,stdout='\n'.join(json.dumps(r) for r in rows),stderr='')
        with patch.object(reader.experiment,'checked',side_effect=checked),patch.object(reader,'binary_for',return_value='/synthetic/client'):
            fatal=mode not in (None,'failed_tool','invalid_answer')
            if fatal:
                with self.assertRaises(ValueError):reader.run_readers(run,True,executor=executor)
            else:
                result=reader.run_readers(run,True,executor=executor)
                self.assertEqual(result['phase'],'complete')
                self.assertEqual(result['reader_sessions'],4)
        after=reader.experiment.load(run/'state.json')
        self.assertEqual(after['calls'],1 if fatal else 4)
        self.assertEqual(after['phase'],'blocked' if fatal else 'complete')
        if mode and not fatal:self.assertEqual(after['failed_reader_checkpoints'],['batch-1'])
        self.assertGreater(after['active_seconds'],0)
        self.assertEqual(len(invoked),after['calls'])
        report=reader.experiment.load(checkpoint/'readers/report.json')
        self.assertEqual(report['all_structural_checks_passed'],not bool(mode))
        self.assertEqual(report['all_sessions_attempted'],not fatal)
        self.assertTrue(report['semantic_review_required'])
        return checkpoint,report

    def test_fake_four_arm_lifecycle_preserves_data_and_no_fact_grade(self):
        checkpoint,report=self.fake_run()
        self.assertEqual(set(report['arms']),set(reader.ARMS))
        for arm in reader.ARMS:
            item=report['arms'][arm]
            self.assertTrue(item['integrity_pass'])
            self.assertEqual(item['factual_accuracy'],'not_graded')
            self.assertIsNone(item['model'])
            self.assertTrue((checkpoint/'readers'/arm/'events.jsonl').is_file())

    def test_fake_unexpected_tool_stops_without_retry(self):self.fake_run('unexpected_tool')
    def test_fake_failed_tool_preserves_failure_and_other_independent_arms(self):
        _,report=self.fake_run('failed_tool')
        self.assertEqual(sum(r['structural_pass'] for r in report['arms'].values()),3)
        self.assertEqual(sum(r['failed_tool_calls'] for r in report['arms'].values()),1)
    def test_fake_invalid_answer_preserves_failure_and_other_independent_arms(self):
        _,report=self.fake_run('invalid_answer')
        self.assertEqual(sum(r['structural_pass'] for r in report['arms'].values()),3)
    def test_fake_incomplete_session_stops_without_retry(self):self.fake_run('incomplete')
    def test_fake_source_tamper_is_integrity_failure(self):self.fake_run('source_tamper')
    def test_fake_wiki_tamper_is_integrity_failure(self):self.fake_run('wiki_tamper')


if __name__=='__main__':unittest.main()
