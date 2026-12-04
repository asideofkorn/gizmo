"""Fictional generic preparation and source isolation checks."""
import copy
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parent))
import prepare
import source_adapter

class GenericPreparationTests(unittest.TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory();self.addCleanup(self.tmp.cleanup);self.root=Path(self.tmp.name)
        self.entries=[{'source_id':f'source-{i}','title':f'Fictional source {i}','text':f'Original statement {i}.\nEvidence line two.'} for i in range(1,5)]
        self.sample={'schema_version':1,'dataset_id':'fictional','source_kind':'test','snapshot_note':'Synthetic only','entries':self.entries}
        self.path=self.root/'sample.json';prepare.write(self.path,self.sample)
        self.chronology={'batches':[{'batch_id':f'batch-{i}','source_ids':[f'source-{i}'],'evaluate':i in (2,4)} for i in range(1,5)]}
        self.questions={'checkpoints':[{'batch_id':f'batch-{i}','questions':[{'question_id':f'q{i}','question':'What is the statement?','partition':'development' if i==2 else 'heldout'}]} for i in (2,4)]}
        self.key=copy.deepcopy(self.questions)
        for cp in self.key['checkpoints']:
            i=cp['batch_id'].split('-')[1]
            cp['questions'][0]['required_facts']=[{'fact_id':f'f{i}','criterion':'Exact statement','source_ids':[f'source-{i}'],'evidence':[{'source_id':f'source-{i}','locator':'line 1'}]}]
    def prefixes(self):return prepare.prefixes(prepare.load_sample(self.path),self.chronology)
    def test_variable_batches_selective_readers_and_arbitrary_partitions(self):
        bundles,batches=self.prefixes();self.assertEqual([len(b['entries']) for b in bundles],[1,2,3,4])
        self.assertEqual(prepare.validate_evaluation(self.questions,self.key,bundles,batches),2)
        self.assertEqual(prepare.plan(self.sample,batches,prepare.DEFAULT_BUDGET)['reader_sessions'],8)
        self.assertNotIn('source-4',json.dumps(bundles[0]))
    def test_plan_counts_source_units_and_native_minimum(self):
        sample=copy.deepcopy(self.sample);sample['entries'][0]['text']='\n'.join('x'*3000 for _ in range(3))
        batches=[{'source_ids':[e['source_id'] for e in sample['entries'][:3]],'evaluate':True},
                 {'source_ids':['source-4'],'evaluate':False}]
        plan=prepare.plan(sample,batches,prepare.DEFAULT_BUDGET)
        self.assertEqual(plan['capture_sessions'],6);self.assertEqual(plan['wiki_sessions'],2)
        self.assertEqual(plan['reader_sessions'],4);self.assertEqual(plan['minimum_native_sessions'],12)
        self.assertIn('domain_drafting',plan['minimum_excludes'])

    def test_oversized_lines_are_intact_and_excess_windows_fail_preflight(self):
        entries={'large':{'text':'x'*7000+'\nlast'}}
        units=prepare.capture_units(['large'],entries)
        self.assertEqual(units[0],{'source_id':'large','start_line':1,'end_line':1,'characters':7000,'oversized_single_line':True})
        self.assertEqual(units[1]['start_line'],2)
        entries={'large':{'text':'\n'.join('x'*3000 for _ in range(33))}}
        with self.assertRaisesRegex(ValueError,'more than 32'):prepare.capture_units(['large'],entries)
        entries={'many':{'text':'\n'.join('x' for _ in range(401))}}
        units=prepare.capture_units(['many'],entries)
        self.assertEqual([(u['start_line'],u['end_line']) for u in units],[(1,200),(201,400),(401,401)])

    def test_excess_windows_fail_before_creating_prepared_output(self):
        sample=copy.deepcopy(self.sample);sample['entries'][0]['text']='\n'.join('x'*3000 for _ in range(33))
        prepare.write(self.path,sample);operator=self.root/'operator';operator.mkdir()
        for name,data in [('chronology.json',self.chronology),('questions.json',self.questions),('grading_key.json',self.key)]:
            prepare.write(operator/name,data)
        runtime=self.root/'runtime';runtime.mkdir();out=self.root/'not-created'
        with self.assertRaisesRegex(ValueError,'more than 32'):
            prepare.prepare(self.path,operator,out,runtime)
        self.assertFalse(out.exists())

    def test_operator_conditions_are_bounded_and_freeze_actual_window_plan(self):
        sample=copy.deepcopy(self.sample);sample['entries'][0]['text']='\n'.join('x'*3000 for _ in range(6))
        prepare.write(self.path,sample);_,batches=prepare.prefixes(prepare.load_sample(self.path),self.chronology)
        default=prepare.plan(sample,batches,prepare.DEFAULT_BUDGET)
        self.assertFalse(default['graph_mode'])
        self.assertTrue(prepare.plan(sample,batches,prepare.DEFAULT_BUDGET,graph_mode=True)['graph_mode'])
        for invalid in ('true',1,None):
            with self.assertRaises(ValueError):prepare.plan(sample,batches,prepare.DEFAULT_BUDGET,graph_mode=invalid)
        selected=prepare.plan(sample,batches,prepare.DEFAULT_BUDGET,capture_window_target_characters=20000,query_evidence_format='compact_v1')
        self.assertEqual(default['capture_window_target_characters'],5000);self.assertEqual(default['query_evidence_format'],'full')
        self.assertEqual(default['capture_sessions'],9);self.assertEqual(selected['capture_sessions'],4)
        for target in (True,0,20001,5000.5,'5000'):
            with self.assertRaises(ValueError):prepare.plan(sample,batches,prepare.DEFAULT_BUDGET,capture_window_target_characters=target)
        for mode in (None,True,'compact_v2'):
            with self.assertRaises(ValueError):prepare.plan(sample,batches,prepare.DEFAULT_BUDGET,query_evidence_format=mode)
        operator=self.root/'operator';operator.mkdir()
        chronology=dict(self.chronology,capture_window_target_characters=20000,query_evidence_format='compact_v1',graph_mode=True)
        for name,data in [('chronology.json',chronology),('questions.json',self.questions),('grading_key.json',self.key)]:prepare.write(operator/name,data)
        runtime=self.root/'runtime';runtime.mkdir();out=self.root/'condition-prepared'
        with patch.object(prepare,'runtime_manifest',return_value={'fixture':'pinned'}):
            prepare.prepare(self.path,operator,out,runtime);manifest=prepare.verify(out)
        self.assertEqual(manifest['plan']['query_evidence_format'],'compact_v1')
        self.assertTrue(manifest['plan']['graph_mode'])
        self.assertEqual(manifest['plan']['capture_window_target_characters'],20000)
        self.assertEqual([(u['start_line'],u['end_line']) for u in manifest['batches'][0]['capture_units']],[(1,6)])

    def test_allocation_and_checkpoint_errors(self):
        for mutate in ('duplicate','unallocated','unknown','empty','bad_eval'):
            c=copy.deepcopy(self.chronology)
            if mutate=='duplicate':c['batches'][1]['source_ids']=['source-1']
            elif mutate=='unallocated':c['batches'].pop()
            elif mutate=='unknown':c['batches'][0]['source_ids']=['future']
            elif mutate=='empty':c['batches'][0]['source_ids']=[]
            else:c['batches'][0]['evaluate']='yes'
            with self.subTest(mutate=mutate),self.assertRaises(ValueError):prepare.prefixes(prepare.load_sample(self.path),c)
    def test_future_evidence_wrong_revision_and_invalid_locator_rejected(self):
        bundles,batches=self.prefixes()
        for evidence in ({'source_id':'source-4','locator':'line 1'},{'source_id':'source-1','revision':'a'*64,'locator':'line 1'}, {'source_id':'source-1','locator':'line 3'}):
            key=copy.deepcopy(self.key);key['checkpoints'][0]['questions'][0]['required_facts'][0]['evidence']=[evidence]
            with self.subTest(evidence=evidence),self.assertRaises(ValueError):prepare.validate_evaluation(self.questions,key,bundles,batches)
    def test_unknown_criteria_cannot_refer_to_future_sources(self):
        bundles,batches=self.prefixes();key=copy.deepcopy(self.key)
        key['checkpoints'][0]['questions'][0]['required_unknowns']=[{'criterion_id':'unknown','criterion':'Unavailable','source_ids':['source-4']}]
        with self.assertRaises(ValueError):prepare.validate_evaluation(self.questions,key,bundles,batches)
    def test_frozen_manifest_and_source_copy_integrity(self):
        operator=self.root/'operator';operator.mkdir()
        for n,obj in [('chronology.json',self.chronology),('questions.json',self.questions),('grading_key.json',self.key)]:prepare.write(operator/n,obj)
        runtime=self.root/'runtime';runtime.mkdir();out=self.root/'prepared'
        with patch.object(prepare,'runtime_manifest',return_value={'fake.py':'a'*64}):
            result=prepare.prepare(self.path,operator,out,runtime);self.assertEqual(result['evaluation_checkpoints'],2)
            self.assertEqual(prepare.verify(out)['dataset_id'],'fictional')
            first=out/'sources/batch-1.json';first.chmod(0o600);first.write_text(first.read_text()+' ')
            with self.assertRaisesRegex(ValueError,'snapshot changed'):prepare.verify(out)
    def test_budget_validation(self):
        self.assertEqual(prepare.bounded_budget({'native_calls':60})['native_calls'],60)
        for bad in ({'native_calls':True},{'active_seconds':21601},{'mystery':2}):
            with self.assertRaises(ValueError):prepare.bounded_budget(bad)
    def test_memory_policy_is_explicit_and_bounded(self):
        _,batches=self.prefixes()
        self.assertEqual(prepare.plan(self.sample,batches,prepare.DEFAULT_BUDGET)['reader_memory_policy'],'available')
        self.assertEqual(prepare.plan(self.sample,batches,prepare.DEFAULT_BUDGET,'guided')['reader_memory_policy'],'guided')
        with self.assertRaises(ValueError):prepare.plan(self.sample,batches,prepare.DEFAULT_BUDGET,'automatic')
    def test_local_sources_need_no_fabricated_url_and_revision_is_exact(self):
        normalized=source_adapter.normalize_entry(self.entries[0]);self.assertIsNone(normalized['url'])
        self.assertEqual(normalized['revision'],source_adapter.sha256(self.entries[0]['text'].encode()))
        with self.assertRaises(ValueError):source_adapter.normalize_entry(dict(self.entries[0],revision='a'*64))
    def test_capture_pagination_is_complete_and_character_bounded(self):
        body='\n'.join(f'{i}: '+('x'*100) for i in range(900))
        entry={'source_id':'long','title':'Long fictional source','text':body}
        path=self.root/'long.json';prepare.write(path,{'schema_version':1,'entries':[entry]})
        archive=source_adapter.FrozenArchive(path,prepare.sha(path));pages=archive.fetch_all('long')
        self.assertGreater(len(pages),4);self.assertEqual('\n'.join(p['content'] for p in pages),body)
        self.assertTrue(all(len(p['content'])<=20000 for p in pages))
    def test_long_single_line_is_explicit_preparation_error(self):
        with self.assertRaisesRegex(ValueError,'line wrapping'):source_adapter.normalize_entry({'source_id':'long','text':'x'*20001})

if __name__=='__main__':unittest.main()
