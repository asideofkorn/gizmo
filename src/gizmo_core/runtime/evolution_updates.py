"""Change some fields of a saved claim when its value moved on, or correct it (DR-027, steps 1, 2 and 4).

An update is an ordinary save: it cites the evidence for the change and keeps the rest of the claim, its
sources, its authors and its history. A correction is the same save with the user's explicit approval,
replacing the whole value. A claim at explicit approval changes only with the user's explicit word again; one
at standing approval also changes with a later event under the same rule.
"""
import copy
import json

import provenance

from evolution import day, digest, projected, text
import evolution_approval as approval_levels
import evolution_batch
import claim_proposals
import standing_rules

UPDATE, CORRECTION = 'update', 'correction'
WHOLE = '*'  # the whole value of a single-value claim
MAX_SOURCES = 16
CLOSED = ('promoted', 'rejected', 'superseded', 'abandoned')
# Fields a new version never inherits: they describe the version that set them.
OWN = ('claim_id', 'domain', 'review', 'repair_id', 'rollback_of', 'rollback_reason', 'basis', 'reason',
       'approval', 'approved_by', 'approval_sources', 'standing_rule', 'protected', 'change_id', 'undo_of', 'writer')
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


def found(engine, state, claim_id):
    row = state.get('claims', {}).get(claim_id)
    if claim_id in state.get('retired_claims', {}):
        raise ValueError('This claim is retired, so it no longer changes. get_claim_history shows what replaced it.')
    if not row:
        raise ValueError('Unknown claim. Use a claim_id returned by query_domain.')
    return row, engine._latest(row)


def may_change(claim, approval):
    """Rule 2 of DR-027: what the owner approved changes only with their word, or a later event under its rule."""
    level = approval_levels.level(claim)
    if level == approval_levels.EXPLICIT and approval != approval_levels.EXPLICIT:
        raise PermissionError("This claim holds a value the user approved, so it changes only with their word. "
                              + approval_levels.CITE + ' For a change over time without their word, capture a '
                              "separate claim with its own dates, or save the change with approval='proposed' and "
                              'ask them.')
    if level == approval_levels.STANDING and approval == approval_levels.NONE:
        raise PermissionError("This claim was set under a standing rule, so it changes with a later event under the "
                              "same rule (approval='standing', see discover's standing_rules) or with the user's "
                              "word. " + approval_levels.CITE)


def prepared(engine, state, claim, sources, changes, value, as_of, correction=False):
    """Check a change against the claim, its contract and the cited sources: (new value, changed fields)."""
    # A correction rests on the user's words alone, so it may replace what a withdrawn source said.
    if not correction and not available(engine._evidence(claim)):
        raise ValueError("This claim's own source is withdrawn or changed, so it cannot be changed.")
    before = claim['value']
    if correction:
        after = copy.deepcopy(value)
    else:
        if isinstance(before, dict) != (changes is not None):
            raise ValueError('This claim has named fields: supply changes={field: new value}.' if isinstance(before, dict)
                             else 'This claim is a single value: supply value.')
        after = {**before, **copy.deepcopy(changes)} if changes is not None else copy.deepcopy(value)
        if changes is not None:
            # Setting a provisional or rolled-back field to null removes it, so the claim can leave
            # provisional_field or rolled_back_field (and an approval can leave the field out).
            import evolution_additions
            active = engine._active(state, claim['domain'])
            if active:
                predicate = projected(claim, active['contract'])[0]['predicate']
                names = set(evolution_additions.unsettled(state, claim['domain']))
                for field, new in changes.items():
                    if new is None and (field in active.get('rolled_back_fields', {}).get(predicate, [])
                                        or field in active.get('provisional_fields', {}).get(predicate, {})
                                        or (predicate, field) in names or (claim['predicate'], field) in names):
                        after.pop(field, None)
    fields = changed_fields(before, after)
    if not fields:
        raise ValueError('The claim already holds these values.')
    if len(json.dumps(after, allow_nan=False)) > 2000:
        raise ValueError('Claim value is too large.')
    if any(entity['canonical'] is None for entity in engine._entity_status({'subject': claim['subject'], 'value': after}).values()):
        raise ValueError('Unknown entity handle; resolve or capture the entity before linking it.')
    active = engine._active(state, claim['domain'])
    contract = (active or {}).get('contract')
    later_event(claim, contract, as_of)
    if not correction and isinstance(after, dict):
        import evolution_additions
        retired = evolution_additions.retired_change(active, claim['domain'],
                                                     projected(claim, contract)[0]['predicate'],
                                                     [field for field in fields if field in after])
        if retired:
            raise ValueError(retired)
    # A correction may not fit the contract; it asks for a model review of the contract instead.
    if contract and not correction and projected(claim, contract)[1] is None:
        shown, issue = projected(claim | {'value': after}, contract)
        if issue:
            import evolution_additions
            undeclared = evolution_additions.refusal(engine._active(state, claim['domain']), claim['domain'],
                                                  shown['predicate'], contract['predicates'].get(shown['predicate']),
                                                  shown['value'])
            if undeclared:
                raise ValueError(undeclared)
            raise ValueError(f"This change does not fit the {claim['domain']} contract ({ISSUES.get(issue, issue)}). "
                             'See query_domain(include_contract=True).')
    if not available(engine._sources(sources)):
        raise ValueError('Cite a saved input or record that is still available; a link alone cannot be checked.')
    return after, fields


def apply(engine, state, claim_id, sources, reason, changes, value, as_of, recorded_at,
          approval='none', approved_by=None, approval_sources=None, correction=False, standing_rule=None):
    row, claim = found(engine, state, claim_id)
    may_change(claim, approval)
    approval_levels.verified(engine, approval, approved_by, approval_sources)
    after, fields = prepared(engine, state, claim, sources, changes, value, as_of, correction)
    before = claim['value']
    if approval == approval_levels.STANDING:
        rule = standing_rules.applied(engine, state, standing_rule, 'update_claim', claim, after, fields, sources)
        approved_by, approval_sources = rule['approved_by'], rule['approval_sources']
        standing_rule = standing_rules.recorded(standing_rule)
    number = row['versions'][-1]['version'] + 1
    # The sources the claim had before its first update support every field no update has replaced.
    base = claim.get('base_sources', claim['sources'])
    updates = {field: item for field, item in claim.get('field_updates', {}).items() if field not in fields}
    # Approval covers only the fields it changed; field_updates keeps that record.
    entry = {'version': number, 'reason': reason, 'as_of': as_of, 'recorded_at': recorded_at,
             'sources': copy.deepcopy(sources), 'approval': approval}
    if approval in (approval_levels.STANDING, approval_levels.EXPLICIT):
        entry |= {'approved_by': approved_by, 'approval_sources': copy.deepcopy(approval_sources)}
    if approval == approval_levels.STANDING:
        entry['standing_rule'] = copy.deepcopy(standing_rule)
    if correction:
        # The user stated the whole value, so their words back every field of it, changed or not. The claim
        # still lists its earlier sources; they no longer support it (see evolution_approval.supporting).
        covered = sorted(after) if isinstance(after, dict) else [WHOLE]
        updates = {field: copy.deepcopy(entry) for field in covered}
    else:
        updates |= {field: copy.deepcopy(entry) for field in fields}
    ordered = [item for _, item in sorted(updates.items(), key=lambda pair: (pair[1]['version'], pair[0]))]
    if correction:
        # Earlier sources no longer support the value, so the oldest give way at the limit; versions keep them all.
        earlier = [source for source in claim['sources'] if source not in sources]
        merged = gathered([earlier[max(0, len(earlier) + len(sources) - MAX_SOURCES):], sources], 'sources')
    else:
        merged = gathered([base, *(item['sources'] for item in ordered)], 'sources')
    # may_change leaves only an agent's own change to an agent's own claim at none.
    level = approval
    stamp = approval_levels.stamp(level)
    # The approval the claim was first saved with, while a field still rests on it.
    first = claim.get('base_approval_sources', [] if claim.get('field_updates') else claim.get('approval_sources') or [])
    uncovered = (set(after) if isinstance(after, dict) else {WHOLE}) - set(updates)
    if level != approval_levels.NONE:
        # The claim stands on every approval that still covers one of its fields (none for older corrections).
        stamp = approval_levels.stamp(level, approved_by, gathered(
            [first if uncovered else [], *(item.get('approval_sources', []) for item in ordered)],
            'approval sources'), standing_rule)
    authors = {source['author'] for source in engine._sources(merged) if source.get('author')}
    retained = {key: copy.deepcopy(item) for key, item in claim.items() if key not in OWN}
    version = {**retained, 'version': number, 'value': after, 'sources': merged,
               'base_sources': copy.deepcopy(base), 'field_updates': updates,
               **({'base_approval_sources': copy.deepcopy(first)} if first else {}),
               'original_authors': sorted(authors | set(claim['original_authors'])),
               'contributor': engine.worker_id or 'local-client',
               'capture_method': CORRECTION if correction else UPDATE, 'recorded_at': recorded_at, **stamp,
               'writer': provenance.current()}
    if version.get('approval') == approval_levels.EXPLICIT:
        import evolution_additions
        evolution_additions.refuse_held(engine, state, claim['domain'], claim['predicate'], after,
                                        claim['value'] if approval_levels.level(claim) == approval_levels.EXPLICIT else None)
    row['versions'].append(version)
    claim_proposals.settle_update(state, claim_id, version, fields)
    nomination = (engine._nominate(state, claim['domain'], 'A correction requires a model review.') if correction
                  else renominate(engine, state, claim['domain']))
    return {'claim_id': claim_id, 'version': number, 'changed_fields': fields, 'approval': level,
            'nomination': nomination}


def later_event(claim, contract, as_of):
    """A dated claim of a temporal predicate keeps its history: a change from a later day is a new claim.

    Updating it in place would rewrite what it said for its earlier dates, while a new dated claim closes it
    and keeps them (DR-027, step 3), so the two tools would give different answers for the same event.
    """
    item, issue = projected(claim, contract)
    spec = (contract or {}).get('predicates', {}).get(item['predicate'])
    if (issue or not spec or not spec['temporal'] or spec['cardinality'] != 'one'
            or not as_of or not claim.get('effective_from') or as_of <= claim['effective_from']):
        return
    raise ValueError(f"This claim holds from {claim['effective_from']}, so a change from {as_of} is a later event. "
                     f"Capture it as a new claim with effective_from='{as_of}' and the same subject and predicate: "
                     'it closes this claim, which stays readable as history. Use update_claim on a dated claim '
                     'only to fix what it said for its own dates (without a later as_of).')


def gathered(groups, label):
    merged = []
    for group in groups:
        merged.extend(copy.deepcopy(source) for source in group if source not in merged)
    if len(merged) > MAX_SOURCES:
        raise ValueError(f'This claim would cite {len(merged)} {label}; a claim cites at most {MAX_SOURCES}.')
    return merged


def renominate(engine, state, domain):
    """Replace a draft this update made stale. Moving a value opens no contract gap, so it starts no draft."""
    if (evolution_batch.active(state, domain)
            or any(c['domain'] == domain and c['status'] not in CLOSED for c in state.get('candidates', {}).values())):
        return engine._nominate(state, domain, 'A claim update changed the evidence for an open draft.')
    return {'status': 'not_needed'}
