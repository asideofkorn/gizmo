"""Durable domain admission and readiness for bounded, sealed evidence batches."""

import copy

FOLLOWUPS = ('domain-draft', 'domain-evaluate')
REPAIRS = ('claim-repair', 'repair-review')
ROOTS = ('claim-extract', 'claim-reconcile')
RESOLVED_REPAIRS = ('applied', 'no_change', 'superseded', 'rolled_back')


def active(state, domain):
    batch_id = state.get('active_batches', {}).get(domain)
    return state.get('batches', {}).get(batch_id)


def blockers(state, batch):
    jobs = state['jobs']
    roots = []
    for work_id in batch['root_work_ids']:
        job = jobs[work_id]
        disposition = job.get('batch_root_resolution') or job.get('result', {}).get('disposition')
        if job['status'] != 'complete' or disposition in ('insufficient', 'unavailable', 'protected_conflict'):
            roots.append({'work_id': work_id, 'status': disposition or job['status']})
    repairs = [
        {'repair_id': repair_id, 'status': state['repairs'][repair_id]['status']}
        for repair_id in batch['repair_ids']
        if state['repairs'][repair_id]['status'] not in RESOLVED_REPAIRS
    ]
    return {'roots': roots, 'repairs': repairs}


def ready(state, batch):
    return not any(blockers(state, batch).values())


def followup_blocker(state, job):
    batch = active(state, job['domain'])
    if not batch:
        return None
    if job['type'] in REPAIRS:
        if any(state['jobs'][work_id]['status'] != 'complete' for work_id in batch['root_work_ids']):
            return 'Batch roots must finish before repairs can run.'
        return None
    if job['type'] not in FOLLOWUPS:
        return None
    candidate_id = job['inputs']['candidate_id']
    if job.get('batch_id') != batch['batch_id'] or candidate_id != batch.get('candidate_id'):
        return 'Work does not belong to the current batch candidate.'
    if not ready(state, batch):
        return 'Batch roots and source-grounded repairs must settle first.'
    return None


def supersede_candidate(state, candidate, status='superseded'):
    candidate['status'] = status
    for job in state.get('jobs', {}).values():
        if job['inputs'].get('candidate_id') == candidate['candidate_id']:
            cancel_job(job, status)


def cancel_job(job, reason):
    if job['status'] in ('ready', 'claimed', 'blocked'):
        job['status'] = 'cancelled'
        job['history'].append({'attempt': job['attempt'], 'status': reason})


def open_batch(state, batch_id, domain, root_work_ids, opened_at):
    if active(state, domain):
        raise ValueError('Admission is closed while the domain has an active batch.')
    for job in state.get('jobs', {}).values():
        if (job['domain'] == domain and job['type'] in (*ROOTS, *REPAIRS)
                and job['work_id'] not in root_work_ids and job['status'] not in ('complete', 'cancelled')):
            raise ValueError('Settle existing unbatched root and repair work before opening a batch.')
    if any(case['domain'] == domain and case['status'] in ('pending', 'awaiting_review', 'blocked')
           for case in state.get('repairs', {}).values()):
        raise ValueError('Settle existing unbatched repairs before opening a batch.')
    for candidate in state.get('candidates', {}).values():
        if candidate['domain'] == domain and candidate['status'] not in ('promoted', 'rejected', 'superseded', 'abandoned'):
            supersede_candidate(state, candidate)
    state['evolution_format'] = max(5, state.get('evolution_format', 1))
    batch = {'batch_id': batch_id, 'domain': domain, 'status': 'active', 'opened_at': opened_at,
             'root_work_ids': root_work_ids, 'repair_ids': [], 'candidate_ids': []}
    state.setdefault('batches', {})[batch_id] = batch
    state.setdefault('active_batches', {})[domain] = batch_id
    for work_id in root_work_ids:
        state['jobs'][work_id]['batch_id'] = batch_id
    return batch


def link_candidate(state, batch, candidate):
    candidate_id = candidate['candidate_id']
    previous = batch.get('candidate_id')
    if previous and previous != candidate_id:
        candidate['supersedes_candidate_id'] = previous
    candidate['batch_id'] = batch['batch_id']
    batch['candidate_id'] = candidate_id
    batch['candidate_ids'].append(candidate_id)


def close(state, batch, status, reason, closed_at):
    batch.update(status=status, closed_at=closed_at, resolution=reason)
    del state['active_batches'][batch['domain']]
    if status == 'abandoned':
        for job in state.get('jobs', {}).values():
            if job.get('batch_id') == batch['batch_id']:
                cancel_job(job, 'batch_abandoned')
        for repair_id in batch['repair_ids']:
            case = state['repairs'][repair_id]
            if case['status'] not in RESOLVED_REPAIRS:
                case['status'] = 'superseded'
                case['resolution'] = 'batch_abandoned'
        current = state.get('candidates', {}).get(batch.get('candidate_id'))
        if current and current['status'] not in ('promoted', 'superseded', 'rejected'):
            supersede_candidate(state, current, 'abandoned')


def view(state, batch, clock, max_attempts):
    result = copy.deepcopy(batch)
    waiting = blockers(state, batch)
    jobs = [job for job in state['jobs'].values() if job.get('batch_id') == batch['batch_id']]
    result['blockers'] = waiting
    result['jobs'] = []
    for job in jobs:
        row = {key: job[key] for key in ('work_id', 'type', 'status', 'attempt', 'expires_at', 'replaces_work_id') if key in job}
        if 'extraction_coverage' in job:
            row['extraction_coverage'] = {key: copy.deepcopy(job['extraction_coverage'][key])
                                          for key in ('status', 'counts') if key in job['extraction_coverage']}
        result['jobs'].append(row)
    result['repair_statuses'] = {key: state['repairs'][key]['status'] for key in batch['repair_ids']}
    result['candidate_statuses'] = {key: state['candidates'][key]['status'] for key in batch['candidate_ids']}
    current = state.get('candidates', {}).get(batch.get('candidate_id'), {})
    unresolved_roots = {row['work_id'] for row in waiting['roots']}
    unresolved_repairs = {row['repair_id'] for row in waiting['repairs']}
    has_blocked_work = any(job['status'] in ('blocked', 'cancelled') or
                           (job['status'] == 'claimed' and job['expires_at'] <= clock
                            and job['attempt'] >= max_attempts)
                           for job in jobs if job['work_id'] in unresolved_roots or job['inputs'].get('repair_id') in unresolved_repairs)
    if batch['status'] != 'active':
        next_action = 'none'
    elif has_blocked_work or any(row['status'] in ('insufficient', 'unavailable', 'protected_conflict') for row in waiting['roots']):
        next_action = 'resolve_blocker_or_close'
    elif waiting['roots']:
        next_action = 'complete_roots'
    elif waiting['repairs']:
        next_action = 'finish_repairs' if not any(row['status'] == 'exhausted' for row in waiting['repairs']) else 'resolve_blocker_or_close'
    else:
        next_action = {'nominated': 'draft', 'drafted': 'evaluate', 'awaiting_review': 'review',
                       'evaluation_failed': 'review_or_close', 'rejected': 'close_or_resolve'}.get(
                           current.get('status'), 'nominate_or_resolve_sources')
        if any(job['inputs'].get('candidate_id') == current.get('candidate_id') and
               job['type'] in FOLLOWUPS and (job['status'] == 'blocked' or
               (job['status'] == 'claimed' and job['expires_at'] <= clock and job['attempt'] >= max_attempts))
               for job in jobs):
            next_action = 'resolve_blocker_or_close'
    result['next_action'] = next_action
    return result
