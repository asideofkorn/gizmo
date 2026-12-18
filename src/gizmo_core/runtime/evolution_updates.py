"""Change some fields of a saved claim when its value moved on (DR-027, step 1).

An update is an ordinary save: it cites the evidence for the change and keeps the rest of the claim, its
sources, its authors and its history. A claim holding the user's correction is left to correct_claim until
say-so levels decide how such claims change.
"""
import copy
import json

from evolution import day, digest, projected, text
import evolution_batch

UPDATE = 'update'
WHOLE = '*'  # the whole value of a single-value claim
MAX_SOURCES = 16
CLOSED = ('promoted', 'rejected', 'superseded', 'abandoned')
ISSUES = {'value_type': 'the kind of value', 'object_fields': 'the fields or their types'}


def changed_fields(before, after):
    if isinstance(before, dict) and isinstance(after, dict):
        return sorted(key for key in before.keys() | after.keys()
                      if key not in before or key not in after or digest(before[key]) != digest(after[key]))
    return [] if digest(before) == digest(after) else [WHOLE]


def available(evidence):
    return all(source['availability'] == 'available' for source in evidence)


def checked(sources, reason, changes, value, as_of):
    text(reason); day(as_of)
    if (changes is None) == (value is None):
        raise ValueError('Supply changes={field: new value} for a claim with named fields, or value for a single-value claim.')
    if changes is not None and (not isinstance(changes, dict) or not changes):
        raise ValueError('changes maps each field to its new value.')
    if not isinstance(sources, list) or not sources:
        raise ValueError('Cite the saved source that shows the change.')


def apply(engine, state, claim_id, sources, reason, changes, value, as_of, recorded_at):
    row = state.get('claims', {}).get(claim_id)
    if not row:
        raise ValueError('Unknown claim. Use a claim_id returned by query_domain.')
    claim = engine._latest(row)
    if claim.get('protected'):
        raise PermissionError("This claim holds the user's correction, which an update does not change. If the user "
                              'wants it changed, correct_claim on the operator profile does that.')
    if not available(engine._evidence(claim)):
        raise ValueError("This claim's own source is withdrawn or changed, so it cannot be updated.")
    before = claim['value']
    if isinstance(before, dict) != (changes is not None):
        raise ValueError('This claim has named fields: supply changes={field: new value}.' if isinstance(before, dict)
                         else 'This claim is a single value: supply value.')
    after = {**before, **copy.deepcopy(changes)} if changes is not None else copy.deepcopy(value)
    fields = changed_fields(before, after)
    if not fields:
        raise ValueError('The claim already holds these values.')
    if len(json.dumps(after, allow_nan=False)) > 2000:
        raise ValueError('Claim value is too large.')
    if any(found['canonical'] is None for found in engine._entity_status({'subject': claim['subject'], 'value': after}).values()):
        raise ValueError('Unknown entity handle; resolve or capture the entity before linking it.')
    contract = (engine._active(state, claim['domain']) or {}).get('contract')
    if contract and projected(claim, contract)[1] is None:
        issue = projected(claim | {'value': after}, contract)[1]
        if issue:
            raise ValueError(f"This change does not fit the {claim['domain']} contract ({ISSUES.get(issue, issue)}). "
                             'See query_domain(include_contract=True).')
    if not available(engine._sources(sources)):
        raise ValueError('Cite a saved input or record that is still available; a link alone cannot be checked.')
    number = row['versions'][-1]['version'] + 1
    # The sources the claim had before its first update support every field no update has replaced.
    base = claim.get('base_sources', claim['sources'])
    updates = {field: item for field, item in claim.get('field_updates', {}).items() if field not in fields}
    updates |= {field: {'version': number, 'reason': reason, 'as_of': as_of, 'recorded_at': recorded_at,
                        'sources': copy.deepcopy(sources)} for field in fields}
    merged = []
    for group in [base, *(item['sources'] for _, item in sorted(updates.items(), key=lambda pair: (pair[1]['version'], pair[0])))]:
        merged.extend(copy.deepcopy(source) for source in group if source not in merged)
    if len(merged) > MAX_SOURCES:
        raise ValueError(f'This claim would cite {len(merged)} sources; a claim cites at most {MAX_SOURCES}.')
    authors = {source['author'] for source in engine._sources(merged) if source.get('author')}
    retained = {key: copy.deepcopy(item) for key, item in claim.items()
                if key not in ('claim_id', 'domain', 'review', 'repair_id', 'rollback_of', 'rollback_reason')}
    row['versions'].append({**retained, 'version': number, 'value': after, 'sources': merged,
                            'base_sources': copy.deepcopy(base), 'field_updates': updates,
                            'original_authors': sorted(authors | set(claim['original_authors'])),
                            'contributor': 'local-client', 'capture_method': UPDATE, 'recorded_at': recorded_at})
    return {'claim_id': claim_id, 'version': number, 'changed_fields': fields,
            'nomination': renominate(engine, state, claim['domain'])}


def renominate(engine, state, domain):
    """Replace a draft this update made stale. Moving a value opens no contract gap, so it starts no draft."""
    if (evolution_batch.active(state, domain)
            or any(c['domain'] == domain and c['status'] not in CLOSED for c in state.get('candidates', {}).values())):
        return engine._nominate(state, domain, 'A claim update changed the evidence for an open draft.')
    return {'status': 'not_needed'}
