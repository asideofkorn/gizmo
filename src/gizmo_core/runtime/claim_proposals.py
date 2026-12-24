"""Claim changes that wait for the owner's answer (DR-027, step 4).

A proposed change is a record of its own, kept beside the claims and never among them. The claim it would
change keeps its value, and nothing that reads claims (retrieval, conflicts, repairs, drafting, or an older
release after a rollback) can take the proposal as in force. query_domain lists those waiting under proposed.

The owner's explicit answer settles one: accept saves the change as an explicit claim version, decline keeps
the claim as it is. Any later change to the same fields settles it too, as accepted when it is the owner's word
for the same value and as superseded otherwise.
"""
import copy

import provenance

import evolution_approval as approval_levels

WAITING, ACCEPTED, DECLINED, SUPERSEDED = 'waiting', 'accepted', 'declined', 'superseded'
MAX_WAITING = 100


def _digest(value):
    from evolution import digest
    return digest(value)


def _part(value, field):
    """A field's value, or the whole of a single value; a one-item list so a missing field differs from null."""
    if field == '*':
        return [value]
    return [value[field]] if isinstance(value, dict) and field in value else []


def _identity(row):
    return _digest([row['action'], row.get('claim_id'), row['subject'], row['predicate'], row.get('changes'),
                    row.get('value'), row.get('effective_from'), row.get('effective_to'), row.get('as_of')])


def _cited(row):
    return {_digest(source) for source in row['sources']}


def _save(state, row):
    rows = state.setdefault('claim_proposals', {})
    for other in rows.values():
        if _identity(other) != _identity(row):
            continue
        if other['status'] == WAITING:
            return {'proposal_id': other['proposal_id'], 'approval': approval_levels.PROPOSED, 'status': 'already_waiting'}
        if other['status'] == DECLINED and _cited(row) <= _cited(other):
            raise ValueError('The user already declined this change on this evidence. Propose it again only with new '
                             'evidence.')
    if sum(other['status'] == WAITING for other in rows.values()) >= MAX_WAITING:
        raise ValueError(f"{MAX_WAITING} changes already wait for the user's answer. Ask about those first.")
    if row['proposal_id'] in rows:
        raise ValueError('Proposal ID already exists.')
    rows[row['proposal_id']] = row
    return {'proposal_id': row['proposal_id'], 'approval': approval_levels.PROPOSED, 'status': WAITING,
            **({'claim_id': row['claim_id']} if row.get('claim_id') else {})}


def propose_update(engine, state, proposal_id, claim_id, sources, reason, changes, value, as_of, recorded_at):
    import evolution_updates
    _, claim = evolution_updates.found(engine, state, claim_id)
    _, fields = evolution_updates.prepared(engine, state, claim, sources, changes, value, as_of)
    return _save(state, {
        'proposal_id': proposal_id, 'action': 'update_claim', 'domain': claim['domain'], 'claim_id': claim_id,
        'base_version': claim['version'], 'subject': claim['subject'], 'predicate': claim['predicate'], 'fields': fields,
        **({'changes': copy.deepcopy(changes)} if changes is not None else {'value': copy.deepcopy(value)}),
        'reason': reason, 'as_of': as_of, 'sources': copy.deepcopy(sources), 'status': WAITING,
        'proposed_by': engine.worker_id or 'local-client', 'recorded_at': recorded_at, 'writer': provenance.current()})


def propose_capture(engine, state, proposal_id, claim, recorded_at):
    # The same checks as a real claim, without publishing one.
    engine._put_claim({}, 'validation-only', **claim)
    if any(found['availability'] != 'available' for found in engine._sources(claim['sources'])):
        raise ValueError('Cite a saved input or record that is still available; a link alone cannot be checked.')
    return _save(state, {'proposal_id': proposal_id, 'action': 'capture_claim', **copy.deepcopy(claim), 'status': WAITING,
                         'proposed_by': engine.worker_id or 'local-client', 'recorded_at': recorded_at, 'writer': provenance.current()})


def _stale(state, row):
    """Whether a field the proposal would change has moved since it was made."""
    if row['action'] != 'update_claim':
        return False
    versions = state['claims'][row['claim_id']]['versions']
    base = next((version for version in versions if version['version'] == row['base_version']), {})
    if 'value' not in base:
        return True
    return any(_digest(_part(base['value'], field)) != _digest(_part(versions[-1]['value'], field)) for field in row['fields'])


def _readable(engine, state, row):
    if any(found['availability'] != 'available' for found in engine._sources(row['sources'])):
        return False
    if row['action'] != 'update_claim':
        return True
    claim = state.get('claims', {}).get(row['claim_id'])
    return bool(claim) and all(found['availability'] == 'available' for found in engine._evidence(engine._latest(claim)))


def affected(engine, state, domain=None):
    """Waiting proposals that rest on withdrawn evidence: listed with which support is gone and which is left,
    never their changes, and never acceptable (see withdrawn_support)."""
    import withdrawn_support
    rows = []
    for _, row in sorted(state.get('claim_proposals', {}).items()):
        if row['status'] != WAITING or (domain is not None and row['domain'] != domain) or _readable(engine, state, row):
            continue
        # Its own evidence first; else the claim it would change, whose withdrawn support also stops it.
        support = withdrawn_support.of_evidence(engine._sources(row['sources']))
        claim = state.get('claims', {}).get(row.get('claim_id')) if row['action'] == 'update_claim' else None
        if support is None and claim:
            support = withdrawn_support.of_evidence(engine._evidence(engine._latest(claim)))
            if support:
                support['of_claim'] = row['claim_id']
        cited = {source['source_id'] for source in row['sources']} | (
            {source['source_id'] for source in engine._evidence(engine._latest(claim))} if claim else set())
        if support and not engine._restricted() & cited:  # nothing about a source this role may not read
            rows.append({**{key: row[key] for key in ('proposal_id', 'claim_id', 'domain', 'action', 'fields') if key in row},
                         'approval': approval_levels.PROPOSED, 'in_force': False, 'can_accept': False,
                         'affected_by_withdrawal': True, 'support': support, 'content_withheld': True})
    return rows


def waiting(engine, state, domain=None):
    """Proposals to show the owner. One whose sources, or whose claim, became unavailable is left out here and,
    when a withdrawal is why, listed by affected."""
    rows = []
    for _, row in sorted(state.get('claim_proposals', {}).items()):
        if row['status'] != WAITING or (domain is not None and row['domain'] != domain) or not _readable(engine, state, row):
            continue
        rows.append({**copy.deepcopy(row), 'approval': approval_levels.PROPOSED, 'in_force': False,
                     'stale': _stale(state, row)})
    return rows


def settle_update(state, claim_id, version, fields):
    """A claim changed: settle the proposals that wait on the fields it changed, and leave the others waiting."""
    for row in state.get('claim_proposals', {}).values():
        if row['status'] != WAITING or row.get('claim_id') != claim_id:
            continue
        proposed = row.get('changes', row.get('value'))
        # A field the owner left as it was is not an answer to a proposal about it.
        if not set(row['fields']) & set(fields):
            continue
        same = all(_digest(_part(proposed, field)) == _digest(_part(version['value'], field)) for field in row['fields'])
        row.update(status=ACCEPTED if same and version['approval'] == approval_levels.EXPLICIT else SUPERSEDED,
                   settled={'claim_id': claim_id, 'version': version['version'], 'recorded_at': version['recorded_at']})


def settle_capture(state, claim):
    """A new claim says what a proposal waits on for the same subject, predicate and dates."""
    keys = ('domain', 'subject', 'predicate', 'value', 'effective_from', 'effective_to')
    for row in state.get('claim_proposals', {}).values():
        if (row['status'] == WAITING and row['action'] == 'capture_claim'
                and _digest([row.get(key) for key in keys]) == _digest([claim.get(key) for key in keys])):
            row.update(status=ACCEPTED if approval_levels.level(claim) == approval_levels.EXPLICIT else SUPERSEDED,
                       settled={'claim_id': claim['claim_id'], 'version': claim['version'],
                                'recorded_at': claim['recorded_at']})


def answer(engine, state, proposal_id, reply, approved_by, approval_sources, claim_id, recorded_at):
    import evolution_updates
    approval_levels.verified(engine, approval_levels.EXPLICIT, approved_by, approval_sources)
    row = state.get('claim_proposals', {}).get(proposal_id)
    if not row:
        raise ValueError('Unknown proposal. Use a proposal_id that query_domain lists under proposed.')
    if row['status'] != WAITING:
        raise ValueError(f"This proposal was already {row['status']}.")
    result = {'proposal_id': proposal_id}
    if reply == 'accept':
        if not _readable(engine, state, row):
            raise ValueError("The proposal's evidence is withdrawn or changed, so it cannot be accepted.")
        if _stale(state, row):
            raise ValueError('The claim changed after this was proposed. Show the user the current value and ask again.')
        if row['action'] == 'update_claim':
            result |= evolution_updates.apply(engine, state, row['claim_id'], row['sources'], row['reason'],
                row.get('changes'), row.get('value'), row['as_of'], recorded_at, approval_levels.EXPLICIT,
                approved_by, approval_sources)
        else:
            claim = {key: row[key] for key in ('domain', 'subject', 'predicate', 'value', 'sources', 'effective_from',
                                               'effective_to', 'origin')}
            result |= engine._save_claim(state, claim_id, claim, approval_levels.stamp(
                approval_levels.EXPLICIT, approved_by, copy.deepcopy(approval_sources)))
    row.update(status=ACCEPTED if reply == 'accept' else DECLINED,
               answer={'reply': reply, 'approval': approval_levels.EXPLICIT, 'approved_by': approved_by,
                       'approval_sources': copy.deepcopy(approval_sources), 'recorded_at': recorded_at})
    return result | {'status': row['status'], 'approval': approval_levels.EXPLICIT}
