"""Bounded source-grounded repair proposals with separately authorized review.

Semantic support is a reviewer judgment, not proved by citation validation.
Application is one fenced transaction; original claim versions never disappear.
"""
import copy
import jsonschema
import provenance
from evolution_evidence import preserve_repair_date
from evolution import digest, text, locator_span, now, worker_value_checked
import evolution_approval
import evolution_batch

MAX_ROUNDS = 2
KINDS = ('claim-repair', 'repair-review')


def result_schema(kind):
    from evolution import Evolution
    replacement=copy.deepcopy(Evolution._result_schema('claim-extract')['properties']['claims']['items'])
    replacement['properties']['sources']['maxItems']=16
    reason={'type':'string','minLength':1,'maxLength':1200}
    if kind=='claim-repair':
        props={'action':{'enum':['replace','no_change','blocked']},'reason':reason,
               'replacement':{'anyOf':[replacement,{'type':'null'}]}}
    else:
        props={'decision':{'enum':['approve','reject','blocked']},'reason':reason,
               'evidence':{'type':'array','maxItems':16,'items':replacement['properties']['sources']['items']}}
    return {'type':'object','additionalProperties':False,'required':list(props),'properties':props}


def fingerprint(engine,state,claim_id,sources):
    row=state.get('claims',{}).get(claim_id)
    if not row:raise ValueError('Unknown repair claim.')
    claim=engine._latest(row)
    return digest({'claim':claim,'evidence':engine._sources(sources),
                   'entities':engine._entity_status(claim)})


def request(engine,state,claim_id,reason,sources=None,candidate_id=None):
    text(reason,'repair reason',1200)
    row=state.get('claims',{}).get(claim_id)
    if not row:raise ValueError('Unknown repair claim.')
    claim=engine._latest(row)
    if evolution_approval.held(claim):raise ValueError('A value the user approved cannot be automatically repaired.')
    # A worker sees the whole claim, so it must still stand on its own evidence, not only on the repair's.
    if any(s['availability']!='available' for s in engine._evidence(claim)):
        raise ValueError("The claim's own evidence is withdrawn or changed; it cannot be repaired.")
    sources=copy.deepcopy(sources if sources is not None else claim['sources'])
    if any(s['availability']!='available' for s in engine._sources(sources)):
        raise ValueError('Repair requires available authorized source evidence.')
    pin=fingerprint(engine,state,claim_id,sources)
    # Reason text and caller operation IDs cannot manufacture duplicate work.
    case_id='er-'+digest([claim_id,pin,sources])[:24]
    cases=state.setdefault('repairs',{})
    if case_id not in cases:
        state['evolution_format'] = max(4, state.get('evolution_format', 1))
        batch = evolution_batch.active(state, claim['domain'])
        if batch:
            for previous_id in batch['repair_ids']:
                previous = cases[previous_id]
                if previous['claim_id'] != claim_id or previous['status'] in evolution_batch.RESOLVED_REPAIRS:
                    continue
                previous.update(status='superseded', superseded_by=case_id)
                for job in state.get('jobs', {}).values():
                    if job['inputs'].get('repair_id') == previous_id:
                        evolution_batch.cancel_job(job, 'superseded')
            batch['repair_ids'].append(case_id)
        cases[case_id]={'repair_id':case_id,'claim_id':claim_id,'domain':claim['domain'],
                        'base_version':claim['version'],'fingerprint':pin,'sources':sources,
                        'reason':reason,'candidate_id':candidate_id,'round':1,'status':'pending',
                        'history':[]}
        case=cases[case_id]
        case['work_id']=engine._job(state,'claim-repair',case['domain'],
                                    {'repair_id':case_id,'round':1},[case_id,1])
    return {k:cases[case_id][k] for k in ('repair_id','claim_id','status','work_id','round')}


def current(engine,state,case):
    if fingerprint(engine,state,case['claim_id'],case['sources'])!=case['fingerprint']:
        raise ValueError('Repair claim, entities or source evidence changed; request a new repair.')
    claim=engine._latest(state['claims'][case['claim_id']])
    if evolution_approval.held(claim):
        raise ValueError('A value the user approved cannot be overwritten by a repair.')
    if any(s['availability']!='available' for s in engine._evidence(claim)):
        raise ValueError('Repair claim evidence is unavailable.')
    if any(s['availability']!='available' for s in engine._sources(case['sources'])):
        raise ValueError('Repair source is unavailable.')
    if case['status']=='awaiting_review' and case['proposal']['action']=='replace':
        if engine._entity_status(case['proposal']['replacement'])!=case['proposal_entities']:
            raise ValueError('Proposed entity references changed after drafting.')


def scoped(engine,sources,bounds):
    if any(s['availability']!='available' for s in engine._sources(sources)):
        raise ValueError('Repair evidence is unavailable.')
    for source in sources:
        start,end=locator_span(source['locator'])
        if not any(source['source_id']==bound['source_id'] and source['revision']==bound['revision']
                   and locator_span(bound['locator'])[0]<=start<=end<=locator_span(bound['locator'])[1]
                   for bound in bounds):
            raise ValueError('Repair evidence must stay within the assigned source intervals.')


def context(engine,state,job):
    case=state['repairs'][job['inputs']['repair_id']]
    if case['round']!=job['inputs']['round']:raise ValueError('Superseded repair round.')
    # If stale/unavailable, return no retained facts. The worker reports a blocker.
    try:current(engine,state,case)
    except ValueError:
        inputs={'repair_id':case['repair_id'],'source_status':'stale_or_unavailable',
                'instruction':'Report a blocker. Request newly authorized evidence; do not infer a replacement.'}
    else:
        inputs={'repair_id':case['repair_id'],'round':case['round'],'source_status':'available',
                'claim':engine._latest(state['claims'][case['claim_id']]),
                'rejection_reason':case['reason'],'feedback':case.get('feedback'),
                'source_evidence':engine._sources(case['sources'],include_content=True),
                'policy':{'protected_corrections':'never_overwrite','max_rounds':MAX_ROUNDS}}
        if job['type']=='repair-review':inputs['proposal']=copy.deepcopy(case['proposal'])
    if len(__import__('json').dumps(inputs))>120000:raise ValueError('Repair context exceeds its bounded budget.')
    return {k:copy.deepcopy(job[k]) for k in ('work_id','type','spec','checkpoint','expires_at')}|{'inputs':inputs}


def accept(engine,state,job,result):
    try:
        jsonschema.validate(result,job['spec']['output_schema'],format_checker=jsonschema.FormatChecker())
    except jsonschema.ValidationError as exc:
        # A result that doesn't fit the job's output format is the worker's to fix, not a server fault.
        path='/'.join(str(part) for part in exc.absolute_path) or 'result'
        raise ValueError(f'Result does not match the job output format at {path}: {exc.message[:300]}') from None
    text(result['reason'],'repair rationale',1200)
    case=state['repairs'][job['inputs']['repair_id']]
    if case['round']!=job['inputs']['round']:raise ValueError('Superseded repair round.')
    blocked=result.get('action')=='blocked' or result.get('decision')=='blocked'
    if blocked:
        if result.get('replacement') is not None:raise ValueError('Blocked work cannot propose a replacement.')
        case.update(status='blocked',blocker=result['reason'])
        return {'repair_id':case['repair_id'],'disposition':'blocked'}
    current(engine,state,case)
    if job['type']=='claim-repair':
        if case['status']!='pending':raise ValueError('Repair no longer awaits a proposal.')
        replacement=result['replacement']
        if result['action']=='replace':
            if replacement is None:raise ValueError('Replacement required.')
            scoped(engine,replacement['sources'],case['sources'])
            worker_value_checked(replacement['value'])
            # Reuse canonical claim validation without publishing any claim.
            engine._put_claim({},'validation-only',case['domain'],**replacement)
            previous = engine._latest(state['claims'][case['claim_id']])
            preserve_repair_date(engine, previous, replacement)
        elif replacement is not None:raise ValueError('no_change requires a null replacement.')
        case.update(proposal=copy.deepcopy(result),proposed_by=engine.worker_id,status='awaiting_review')
        case['proposal_entities']=engine._entity_status(replacement) if replacement is not None else {}
        review_id=engine._job(state,'repair-review',case['domain'],
                              {'repair_id':case['repair_id'],'round':case['round'],'proposed_by':engine.worker_id},[case['repair_id'],case['round']])
        case['review_work_id']=review_id
        return {'repair_id':case['repair_id'],'next_work_id':review_id,'disposition':'awaiting_independent_review'}
    if not engine.repair_reviewer or engine.worker_id==case['proposed_by']:
        raise PermissionError('A separately authorized independent repair reviewer is required.')
    if case['status']!='awaiting_review':raise ValueError('Repair no longer awaits review.')
    case['history'].append({'round':case['round'],'proposal':copy.deepcopy(case['proposal']),
                            'proposed_by':case['proposed_by'],'review':copy.deepcopy(result),
                            'reviewed_by':engine.worker_id,'recorded_at':now()})
    if result['decision']=='reject':
        if case['round']>=MAX_ROUNDS:case.update(status='exhausted',feedback=result['reason'])
        else:
            case.update(round=case['round']+1,status='pending',feedback=result['reason'])
            case['work_id']=engine._job(state,'claim-repair',case['domain'],
                {'repair_id':case['repair_id'],'round':case['round']},[case['repair_id'],case['round']])
        return {'repair_id':case['repair_id'],'disposition':case['status']}
    scoped(engine,result['evidence'],case['sources'])
    proposal=case['proposal']
    if proposal['action']=='no_change':
        case.update(status='no_change',reviewed_by=engine.worker_id)
        return {'repair_id':case['repair_id'],'disposition':'no_change'}
    replacement=proposal['replacement']
    scoped(engine,replacement['sources'],case['sources'])
    # Approval must cite every replacement span, not just an unrelated available line.
    scoped(engine,replacement['sources'],result['evidence'])
    worker_value_checked(replacement['value'])
    temp={};engine._put_claim(temp,'validation-only',case['domain'],**replacement)
    version=temp['claims']['validation-only']['versions'][0]
    row=state['claims'][case['claim_id']];previous=row['versions'][-1]
    date_evidence = preserve_repair_date(engine, engine._latest(row), replacement)
    if date_evidence is not None:
        version['date_evidence'] = date_evidence
    version.update(subject=replacement['subject'],predicate=replacement['predicate'],
                   version=previous['version']+1,contributor=case['proposed_by'],
                   capture_method='reviewed_repair',repair_id=case['repair_id'],
                   review={'worker_id':engine.worker_id,'work_id':job['work_id'],'reason':result['reason'],
                           'verification':'independent_agent_review','evidence':copy.deepcopy(result['evidence'])})
    row['versions'].append(version)
    case.update(status='applied',applied_version=version['version'],reviewed_by=engine.worker_id)
    nomination=engine._nominate(state,case['domain'],'Reviewed claim repair requires contract reevaluation.')
    return {'repair_id':case['repair_id'],'disposition':'applied','claim_id':case['claim_id'],
            'version':version['version'],'nomination':nomination}


def rollback(engine,state,repair_id,reason):
    case=state.get('repairs',{}).get(repair_id)
    if not case or case['status']!='applied':raise ValueError('Only an applied repair can be rolled back.')
    row=state['claims'].get(case['claim_id'])
    if not row:raise ValueError('The repaired claim was retired or erased; reconcile explicitly.')
    latest=row['versions'][-1]
    if latest['version']!=case['applied_version'] or latest.get('repair_id')!=repair_id or evolution_approval.held(latest):
        raise ValueError('Later claim writes prevent rollback; reconcile explicitly.')
    previous=copy.deepcopy(row['versions'][-2])
    if 'value' not in previous:raise ValueError('The version before the repair was erased; reconcile explicitly.')
    scoped(engine,previous['sources'],previous['sources'])
    if any(v['canonical'] is None for v in engine._entity_status(engine._latest({**row,'versions':[previous]})).values()):
        raise ValueError('Previous claim references unavailable entities.')
    previous.update(version=latest['version']+1,recorded_at=now(),rollback_of=repair_id,
                    rollback_reason=reason,writer=provenance.current())
    row['versions'].append(previous);case['status']='rolled_back'
    engine._nominate(state,case['domain'],'Repair rollback requires contract reevaluation.')
    return {'repair_id':repair_id,'claim_id':case['claim_id'],'version':previous['version'],'disposition':'rolled_back'}
