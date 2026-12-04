"""One bounded native source-extraction smoke; never promotes its proposal."""
import argparse
import hashlib
import importlib
import json
import os
from pathlib import Path
import sys

import scenario


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runtime',type=Path,required=True)
    parser.add_argument('--out',type=Path,required=True)
    parser.add_argument('--client',choices=['codex','claude'],required=True)
    parser.add_argument('--repeats',type=int,choices=range(1,11),default=1)
    args=parser.parse_args()
    root=Path(__file__).resolve().parents[2]
    output=args.out.resolve();runtime=args.runtime.resolve(strict=True)
    if output.exists() or output.is_relative_to(root):parser.error('Use a new private output directory')
    os.umask(0o077);output.mkdir(parents=True)
    sys.path.insert(0,str(runtime))
    Core=importlib.import_module('core').Core;Evolution=importlib.import_module('evolution').Evolution
    worker_module=importlib.import_module('evolution_worker')
    fixture=json.loads((Path(__file__).with_name('fixtures.json')).read_text())['cases'][0]
    reports=[]
    for repeat in range(1,args.repeats+1):
        folder=output/f'repeat-{repeat}';folder.mkdir()
        reports.append(run_case(folder,runtime,args.client,fixture,Core,Evolution,worker_module))
    scenario.write(output/'report.json',{'client':args.client,'repeats':args.repeats,'runs':reports})


def run_case(output,runtime,client,fixture,Core,Evolution,worker_module):
    workspace=output/'workspace';workspace.mkdir();(workspace/'.gizmo-workspace').touch()
    scenario.git(workspace,'init','-q');scenario.git(workspace,'add','.')
    scenario.git(workspace,'-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-qm','Fictional extraction seed')
    core=Core(workspace,writable=True)
    captured=core.capture_input(operation_id=scenario.op(),title='Fictional source',input_type='observation',content=fixture['source'],
        coverage='full',author='Fictional source publisher',captured='2026-12-03',tags=['fictional','extraction'],expected_revision=core.discover()['revision'])
    reviewer=Evolution(workspace,writable=True,can_execute=True)
    reviewer.bootstrap_domain(scenario.op(),fixture['domain'],fixture['initial_contract'],'Reviewed fictional initial contract',reviewer.discover_evolution()['revision'])
    source={'source_id':captured['result']['source_id'],'revision':captured['revision'],'locator':'lines 1-3'}
    queued=reviewer.enqueue_evolution_work(scenario.op(),'claim-extract',fixture['domain'],[source],reviewer.discover_evolution()['revision'])
    before={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in runtime.glob('*.py')}
    scenario.write(output/'manifest.json',{'runtime':before,'client':client,'runner_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),'source_id':source['source_id'],'scope':'one extraction smoke; no promotion'})
    original=worker_module._execute;worker_module._execute=scenario.PrivateTrace(output/'worker-traces',original)
    try:
        result=worker_module.run(Evolution(workspace,writable=True,worker_id='extract-'+client),client=client,max_jobs=4,timeout=120,total_seconds=300)
    finally:worker_module._execute=original
    discovery=reviewer.discover_evolution();view=reviewer.query_domain(fixture['domain'])
    after={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in runtime.glob('*.py')}
    report={'worker':result,'runtime_unchanged':before==after,'claims':len(view['matches'])+len(view['provisional']),
            'source_gaps':len(view['gaps']),'schema_version':view['version'],'promotion_performed':False,
            'source_support_semantic_review_required':True,'extraction_work_id':queued['result']['work_id']}
    scenario.write(output/'report.json',report);scenario.write(output/'discovery.json',discovery);scenario.write(output/'query.json',view)
    print(json.dumps(report,indent=2))
    if before!=after:raise SystemExit('Runtime changed during extraction smoke')
    return report


if __name__=='__main__':main()
