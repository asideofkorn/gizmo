"""Freeze dataset-independent private source prefixes and evaluator material."""
import argparse
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import source_adapter

HERE=Path(__file__).resolve().parent
REPO=HERE.parents[1]
RUNTIME_REQUIRED=('core.py','evolution.py','evolution_worker.py','evolution_identity.py','store.py','gateway.py','entity_domain.py')
DEFAULT_BUDGET={'native_calls':80,'active_seconds':4500,'per_call_seconds':180,'worker_seconds':600,'worker_jobs_per_batch':16}

def sha(path):return hashlib.sha256(Path(path).read_bytes()).hexdigest()
def write(path,value):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    path.write_text(json.dumps(value,indent=2,ensure_ascii=False,allow_nan=False)+'\n');path.chmod(0o600)
def runtime_manifest(runtime):
    runtime=Path(runtime).resolve(strict=True)
    if any(not (runtime/n).is_file() or (runtime/n).is_symlink() for n in (*RUNTIME_REQUIRED,'BUILD.json')):raise ValueError('Use a complete frozen installed runtime.')
    build=json.loads((runtime/'BUILD.json').read_text());version=build.get('version')
    if not isinstance(version,str) or not re.fullmatch(r'\d+\.\d+\.\d+(?:\.[a-z]+\d+)?',version):raise ValueError('Runtime needs a versioned BUILD.json.')
    if (runtime/'VERSION').exists() and (runtime/'VERSION').read_text().strip()!=version:raise ValueError('Runtime version files disagree.')
    files=[p for p in runtime.iterdir() if p.suffix=='.py' or p.name in ('BUILD.json','VERSION')]
    if any(not p.is_file() or p.is_symlink() for p in files):raise ValueError('Runtime files must be regular frozen inputs.')
    manifest={p.name:sha(p) for p in sorted(files)}
    if (runtime/'worker_skills.py').is_file():
        asset=Path('skills/gizmo-worker/SKILL.md');path=runtime/asset
        if not path.is_file():path=runtime.parents[1]/asset
        manifest[str(asset)]=sha(path)
    return manifest
def harness_manifest():
    files=[*HERE.glob('*.py'),HERE/'PROTOCOL.md',HERE/'README.md']
    if any(not p.is_file() or p.is_symlink() for p in files):raise ValueError('Complete generic harness before freezing.')
    return {p.name:sha(p) for p in sorted(files)}
def dependency_manifest():
    names=('evals/ontology-evolution/run.py',)
    return {n:sha(REPO/n) for n in names}
def bounded_budget(raw):
    if raw is None:raw={}
    if not isinstance(raw,dict) or set(raw)-set(DEFAULT_BUDGET):raise ValueError('Unknown experiment budget setting.')
    result=DEFAULT_BUDGET|raw
    caps={'native_calls':500,'active_seconds':21600,'per_call_seconds':600,'worker_seconds':1800,'worker_jobs_per_batch':64}
    for name,value in result.items():
        if type(value) is not int or not 1<=value<=caps[name]:raise ValueError('Budget must be bounded positive integers.')
    return result

def load_sample(path):
    path=Path(path).resolve(strict=True)
    if path.is_relative_to(REPO) or path.stat().st_size>source_adapter.MAX_BUNDLE_BYTES:raise ValueError('Source corpus must be private, outside repository and bounded.')
    data=json.loads(path.read_text())
    if data.get('schema_version')!=1 or not source_adapter.IDENTIFIER.fullmatch(data.get('dataset_id','')):raise ValueError('Provide schema_version 1 and a dataset slug.')
    entries=data.get('entries')
    if not isinstance(entries,list) or not 1<=len(entries)<=1000:raise ValueError('Provide 1–1000 source entries.')
    normalized=[source_adapter.normalize_entry(e) for e in entries]
    if len({e['source_id'] for e in normalized})!=len(normalized):raise ValueError('Source IDs must be unique.')
    for field in ('source_kind','snapshot_note'):
        if field in data and (not isinstance(data[field],str) or len(data[field])>4000):raise ValueError('Invalid dataset metadata.')
    return {'schema_version':1,'dataset_id':data['dataset_id'],'source_kind':data.get('source_kind','frozen_sources'),
            'snapshot_note':data.get('snapshot_note','Controlled exposure of frozen snapshots; availability history is not implied.'),'entries':normalized}

def prefixes(sample,chronology):
    batches=chronology.get('batches') if isinstance(chronology,dict) else None
    if not isinstance(batches,list) or not 1<=len(batches)<=100:raise ValueError('Provide 1–100 exposure batches.')
    by_id={e['source_id']:e for e in sample['entries']};seen=[];result=[];normalized=[]
    for i,batch in enumerate(batches,1):
        if not isinstance(batch,dict) or batch.get('batch_id',f'batch-{i}')!=f'batch-{i}':raise ValueError('Batch IDs must be sequential batch-N.')
        ids=batch.get('source_ids');evaluate=batch.get('evaluate',True)
        if not isinstance(ids,list) or not ids or any(not isinstance(s,str) or s not in by_id or s in seen for s in ids) or len(set(ids))!=len(ids):raise ValueError('Every batch must introduce unique available source IDs.')
        if type(evaluate) is not bool:raise ValueError('evaluate must be boolean.')
        seen+=ids
        result.append({**{k:v for k,v in sample.items() if k!='entries'},'entries':[copy.deepcopy(by_id[s]) for s in seen]})
        normalized.append({'batch_id':f'batch-{i}','source_ids':ids,'evaluate':evaluate})
    if set(seen)!=set(by_id):raise ValueError('Every source must occur in exactly one exposure batch.')
    if not any(b['evaluate'] for b in normalized):raise ValueError('At least one evaluated checkpoint required.')
    return result,normalized

def validate_evaluation(questions,key,bundles,batches):
    expected={b['batch_id'] for b in batches if b['evaluate']};all_questions={};all_keys={}
    for document,out in ((questions,all_questions),(key,all_keys)):
        checkpoints=document.get('checkpoints') if isinstance(document,dict) else None
        if not isinstance(checkpoints,list) or len(checkpoints)!=len(expected):raise ValueError('Provide question/key checkpoints exactly at evaluate=true batches.')
        if {cp.get('batch_id') for cp in checkpoints if isinstance(cp,dict)}!=expected:raise ValueError('Unknown or duplicate evaluation checkpoint.')
        for cp in checkpoints:
            rows=cp.get('questions')
            if not isinstance(rows,list) or not 1<=len(rows)<=16:raise ValueError('Each evaluated checkpoint needs 1–16 questions.')
            ids=[]
            for q in rows:
                qid=q.get('question_id') if isinstance(q,dict) else None
                if not isinstance(qid,str) or not qid.strip() or len(qid)>80 or qid in ids:raise ValueError('Invalid or duplicate question ID.')
                ids.append(qid)
                if q.get('partition') not in ('development','heldout'):raise ValueError('Each question/key needs development or heldout partition.')
                out[(cp['batch_id'],qid)]=q
    if set(all_questions)!=set(all_keys) or any(q['partition']!=all_keys[k]['partition'] for k,q in all_questions.items()):raise ValueError('Questions/keys/partitions must correspond.')
    for pair,q in all_questions.items():
        if not isinstance(q.get('question'),str) or not q['question'].strip() or len(q['question'])>12000:raise ValueError('Question text required and bounded.')
    for (batch_id,_),q in all_keys.items():
        bundle=bundles[int(batch_id.removeprefix('batch-'))-1];visible={e['source_id']:e for e in bundle['entries']}
        refs=set(q.get('expected_source_ids',q.get('expected_sample_ids',[])))
        for fact in [*q.get('required_facts',[]),*q.get('required_unknowns',[])]:
            refs.update(fact.get('source_ids',[]))
            for evidence in fact.get('evidence',[]):
                refs.add(evidence['source_id']);entry=visible.get(evidence['source_id'])
                if entry is None:raise ValueError('Grading evidence refers to future/unknown source.')
                if evidence.get('revision',entry['revision'])!=entry['revision']:raise ValueError('Grading evidence revision mismatch.')
                if 'locator' in evidence:
                    start,end=source_adapter.span(evidence['locator'])
                    if end>len(entry['text'].splitlines()):raise ValueError('Grading evidence locator outside source.')
        if not refs<=set(visible):raise ValueError('Grading key refers to future/unknown source.')
    return len(all_questions)

CAPTURE_TARGET_CHARACTERS=5000

def capture_units(source_ids,entries,target_characters=CAPTURE_TARGET_CHARACTERS):
    """Plan original line windows; each source line is exposed exactly once.

    A single oversized line stays intact (the source adapter caps it at 20k).
    More than 32 windows requires smaller operator exposure batches, before any
    native execution. Never silently drop lines or exceed the claim ceiling.
    """
    if type(target_characters) is not int or not 1<=target_characters<=20000:raise ValueError('Capture window target must be an integer from 1 to 20000.')
    if not source_ids or len(set(source_ids))!=len(source_ids):raise ValueError('Capture needs distinct ordered sources.')
    units=[]
    for source_id in source_ids:
        lines=entries[source_id]['text'].splitlines();start=1
        while start<=len(lines):
            end=start;size=len(lines[start-1])
            while end<len(lines) and end-start+1<200 and size+1+len(lines[end])<=target_characters:
                size+=1+len(lines[end]);end+=1
            units.append({'source_id':source_id,'start_line':start,'end_line':end,
                          'characters':size,'oversized_single_line':size>target_characters})
            start=end+1
    if len(units)>32:raise ValueError('Capture requires more than 32 line windows; split the exposure batch before execution.')
    return units

def plan(sample,batches,budget,reader_memory_policy='available',capture_window_target_characters=CAPTURE_TARGET_CHARACTERS,query_evidence_format='full',graph_mode=False):
    if type(graph_mode) is not bool:raise ValueError('graph_mode must be boolean.')
    if reader_memory_policy not in ('available','guided'):raise ValueError('Choose available or guided reader memory policy.')
    if query_evidence_format not in ('full','compact_v1'):raise ValueError('Choose full or compact_v1 query evidence.')
    reads=sum(b['evaluate'] for b in batches)
    entries={e['source_id']:e for e in sample['entries']}
    captures=sum(len(capture_units(b['source_ids'],entries,capture_window_target_characters)) for b in batches)
    return {'experiment_kind':'knowledge-evolution','schema_version':1,'dataset_id':sample['dataset_id'],
            'arms':['direct','wiki','claims','evolved'],'capture_batches':len(batches),'evaluation_checkpoints':reads,
            'reader_sessions':4*reads,'capture_sessions':captures,'wiki_sessions':len(batches),'budget':budget,
            'reader_memory_policy':reader_memory_policy,'capture_window_target_characters':capture_window_target_characters,
            'query_evidence_format':query_evidence_format,'graph_mode':graph_mode,
            'minimum_native_sessions':captures+len(batches)+4*reads,
            'minimum_excludes':['domain_drafting','independent_review','semantic_grading'],
            'native_execution_started':False,'promotion_policy':'explicit_review_receipt','historical_replay_valid':False,
            'primary_comparison':'same captured claims, provisional view versus reviewed contract evolution',
            'claim':'Exploratory repetitions; structural fit and tool completion do not establish semantic accuracy.'}

def prepare(sample_path,operator,out,runtime):
    out=Path(out).absolute();operator=Path(operator).resolve(strict=True);runtime=Path(runtime).resolve(strict=True)
    if out.exists() or out.is_symlink() or out.resolve().is_relative_to(REPO) or operator.is_relative_to(REPO):raise ValueError('Use new private output/operator directories outside repository.')
    sample=load_sample(sample_path);chronology=json.loads((operator/'chronology.json').read_text())
    bundles,batches=prefixes(sample,chronology);budget=bounded_budget(chronology.get('budget'))
    questions=json.loads((operator/'questions.json').read_text());key=json.loads((operator/'grading_key.json').read_text())
    count=validate_evaluation(questions,key,bundles,batches)
    launch=plan(sample,batches,budget,chronology.get('reader_memory_policy','available'),
                chronology.get('capture_window_target_characters',CAPTURE_TARGET_CHARACTERS),chronology.get('query_evidence_format','full'),chronology.get('graph_mode',False))
    frozen_runtime=runtime_manifest(runtime);frozen_harness=harness_manifest();frozen_dependencies=dependency_manifest()
    os.umask(0o077);out.mkdir(parents=True,mode=0o700)
    manifest={'experiment_kind':'knowledge-evolution','schema_version':1,'dataset_id':sample['dataset_id'],'sample_sha256':sha(sample_path),
              'runtime':frozen_runtime,'runtime_path':str(runtime),'harness':frozen_harness,'dependencies':frozen_dependencies,'batches':[],'operator':{},'plan':launch}
    for bundle,batch in zip(bundles,batches):
        path=out/'sources'/f"{batch['batch_id']}.json";write(path,bundle);path.chmod(0o400)
        manifest['batches'].append({'batch_id':batch['batch_id'],'bundle':str(path.relative_to(out)),'sha256':sha(path),
                                  'new_source_ids':batch['source_ids'],'evaluate':batch['evaluate'],'visible_count':len(bundle['entries']),
                                  'capture_units':capture_units(batch['source_ids'],{e['source_id']:e for e in bundle['entries']},launch['capture_window_target_characters'])})
    for name in ('questions.json','grading_key.json','chronology.json',*[n for n in ('coverage_audit.json','selection_manifest.json','evaluation_protocol.json') if (operator/n).exists()]):
        path=out/'operator'/name;path.parent.mkdir(parents=True,exist_ok=True,mode=0o700);path.write_bytes((operator/name).read_bytes());path.chmod(0o400);manifest['operator'][name]=sha(path)
    write(out/'manifest.json',manifest);(out/'manifest.json').chmod(0o400);write(out/'launch-plan.json',launch)
    return {'prepared':True,'dataset_id':sample['dataset_id'],'source_entries':len(sample['entries']),'prefix_counts':[len(x['entries']) for x in bundles],
            'evaluation_checkpoints':sum(b['evaluate'] for b in batches),'questions':count,'manifest_sha256':sha(out/'manifest.json'),'native_execution_started':False}

def verify(prepared):
    prepared=Path(prepared).resolve(strict=True);m=json.loads((prepared/'manifest.json').read_text())
    if m.get('experiment_kind')!='knowledge-evolution' or m.get('schema_version')!=1:raise ValueError('Wrong generic experiment.')
    for b in m['batches']:
        path=(prepared/b['bundle']).resolve(strict=True)
        if not path.is_relative_to(prepared/'sources') or sha(path)!=b['sha256']:raise ValueError('Prefix snapshot changed.')
    for name,digest in m['operator'].items():
        path=(prepared/'operator'/name).resolve(strict=True)
        if not path.is_relative_to(prepared/'operator') or sha(path)!=digest:raise ValueError('Frozen operator material changed.')
    if runtime_manifest(m['runtime_path'])!=m['runtime']:raise ValueError('Frozen runtime changed.')
    if dependency_manifest()!=m.get('dependencies') or harness_manifest()!=m['harness']:raise ValueError('Frozen helper/harness/protocol changed; register a new round.')
    return m

def main():
    p=argparse.ArgumentParser(description=__doc__);sub=p.add_subparsers(dest='action',required=True);make=sub.add_parser('prepare')
    for name in ('sample','operator','out','runtime'):make.add_argument('--'+name,type=Path,required=True)
    check=sub.add_parser('verify');check.add_argument('prepared',type=Path);a=p.parse_args()
    result=prepare(a.sample,a.operator,a.out,a.runtime) if a.action=='prepare' else {'verified':bool(verify(a.prepared))}
    print(json.dumps(result,indent=2))
if __name__=='__main__':main()
