"""A claim's earlier versions, and the changes that rest on them (DR-027, step 5).

history   reads every version of a claim, withholding any whose support was withdrawn or purged.
relabel   gives an older correction back its sources, authors and approval by field. A correction saved before
          approval levels emptied all three and reads as the owner's for the whole claim.
retire    takes a claim out of force, optionally splitting its fields into new claims in the same step.
undo      reverses a relabel or a retirement.

What each field rests on is worked out from the claim's own versions (supported). A caller never supplies it, so
none of these can invent a source or lower a level: a field an older correction changed stays explicit, and
every other field returns to what the version before the correction recorded.

A retired claim moves whole, with every version, from claims to the retired_claims collection. Nothing that
reads claims (retrieval, conflicts, repairs, drafting, or an older release after a rollback) can then take it
as in force. Who approved a change is a record of its own in claim_changes, so withdrawing those words later
does not bring a retired claim back or hide the claims that replaced it.
"""
import copy

import provenance

import claim_proposals
import evolution_approval as approval_levels
import evolution_batch
import evolution_updates

WHOLE = evolution_updates.WHOLE
RELABEL, RETIRE, UNDO = 'relabel', 'retire', 'undo'
MAX_CLAIMS = 16
MAX_PARTS = 8
MISFITS = ('undeclared_predicate', 'value_type', 'object_fields', 'temporal_value')  # why a claim doesn't fit its contract
# What a reader sees of a version. Repair reviews and quoted date evidence stay internal.
SHOWN = ('version', 'value', 'effective_from', 'effective_to', 'sources', 'field_updates', 'origin', 'contributor',
         'original_authors', 'capture_method', 'recorded_at', 'reason', 'approved_by', 'approval_sources',
         'standing_rule', 'repair_id', 'rollback_of', 'rollback_reason', 'change_id', 'undo_of', 'writer')


def _fields(value):
    return sorted(value) if isinstance(value, dict) else [WHOLE]


def older_correction(version):
    """A correction saved before approval levels: protected, with no level, sources or authors."""
    return bool(version.get('protected')) and 'approval' not in version


def needs_relabel(claim):
    """Whether part of the claim still rests on an older correction, which recorded no sources."""
    updates = claim.get('field_updates') or {}
    return older_correction(claim) or bool(
        updates and set(_fields(claim['value'])) - set(updates) and not claim.get('base_sources'))


def _entry(version, **own):
    """What a field rests on, in the shape field_updates already uses."""
    level = approval_levels.level(version)
    entry = {'version': version['version'], 'reason': version.get('reason'), 'as_of': None,
             'recorded_at': version.get('recorded_at'), 'sources': version.get('sources') or [], 'approval': level}
    if level != approval_levels.NONE:
        entry |= {key: version[key] for key in ('approved_by', 'approval_sources', 'standing_rule') if key in version}
    return copy.deepcopy(entry | own)


def _copied(versions, index):
    """The version an undo or a repair rollback restored, if this one did."""
    version = versions[index]
    if version.get('capture_method') == UNDO:
        key, made_by = 'change_id', version.get('undo_of')
    elif version.get('rollback_of'):
        key, made_by = 'repair_id', version['rollback_of']
    else:
        return None
    return next((at - 1 for at in range(index - 1, 0, -1) if versions[at].get(key) == made_by), None)


def supported(versions):
    """For each version, {field: what it rests on}, or None where an erased version makes that unknowable.

    pending marks a field an older correction changed: the owner approved it, but no words were recorded.
    """
    known = []
    for index, version in enumerate(versions):
        source = _copied(versions, index)
        if 'value' not in version:
            known.append(None)
        elif source is not None and known[source] is not None:
            known.append(copy.deepcopy(known[source]))
        else:
            at = index if source is None else source
            known.append(_support(version, versions[at - 1] if at else None, known[at - 1] if at else None))
    return known


def _support(version, previous, before):
    fields, updates = _fields(version['value']), version.get('field_updates') or {}
    if older_correction(version):
        if before is None:
            return None
        changed = set(evolution_updates.changed_fields(previous['value'], version['value']))
        return {field: (_entry(version, pending=True) if field in changed or WHOLE in changed or field not in before
                        else copy.deepcopy(before[field])) for field in fields}
    if not updates:
        return {field: _entry(version) for field in fields}
    result = {}
    for field in fields:
        if field in updates:
            result[field] = {'approval': approval_levels.NONE, **copy.deepcopy(updates[field])}
        elif before is not None and field in before:
            result[field] = copy.deepcopy(before[field])
        elif version.get('base_sources'):
            # The version before was erased. This one still records what its first save rested on; an approval
            # there is read as the owner's own, the level that protects most.
            first = version.get('base_approval_sources')
            result[field] = _entry({'version': 0, 'sources': version['base_sources'], **({
                'approval': approval_levels.EXPLICIT, 'approved_by': version.get('approved_by'),
                'approval_sources': first} if first else {'approval': approval_levels.NONE})})
        else:
            return None
    return result


def _bindings(support):
    found = []
    for entry in support.values():
        found.extend(source for source in [*entry['sources'], *(entry.get('approval_sources') or [])] if source not in found)
    return found


def _checked(engine, bindings):
    return [found for start in range(0, len(bindings), 16) for found in engine._sources(bindings[start:start + 16])]


def _available(engine, bindings):
    return evolution_updates.available(_checked(engine, bindings))


def _located(state, claim_id):
    row = state.get('claims', {}).get(claim_id) or state.get('retired_claims', {}).get(claim_id)
    if not row:
        raise ValueError('Unknown claim. Use a claim_id returned by query_domain.')
    return row


# Reading

def history(engine, state, claim_id, limit, offset):
    row = _located(state, claim_id)
    versions, support = row['versions'], supported(row['versions'])
    page = [_shown(engine, row, *found) for found in list(zip(versions, support))[offset:offset + limit]]
    latest = _shown(engine, row, versions[-1], support[-1])
    readable = latest['status'] == 'available'
    result = {'claim_id': claim_id, 'status': 'retired' if 'retired' in row else 'saved', 'versions': page,
              'total_versions': len(versions), 'offset': offset, 'limit': limit,
              'next_offset': offset + limit if len(versions) > offset + limit else None,
              'changes': [_change(engine, change, readable) for _, change in sorted(
                  state.get('claim_changes', {}).items(), key=lambda item: item[1]['recorded_at'])
                  if claim_id in [*change['claims'], *change['created']]]}
    for key in ('retired', 'split_from'):
        if key in row:
            result[key] = copy.deepcopy(row[key])
    if readable:
        current = engine._latest(row)
        result |= {key: current[key] for key in ('domain', 'subject', 'predicate')}
        result['needs_relabel'] = needs_relabel(current)
        result['fields'] = {field: _field(entry) for field, entry in support[-1].items()}
    return result


def _shown(engine, row, version, support):
    if 'value' not in version:
        return {'version': version['version'], 'status': 'withdrawn', 'details_withheld': True}
    evidence = _checked(engine, _bindings(support)) if support is not None else []
    if support is None or not evolution_updates.available(evidence):
        return {'version': version['version'], 'status': 'source_unavailable', 'details_withheld': True, 'sources': [
            {key: item[key] for key in ('source_id', 'revision', 'locator', 'availability')} for item in evidence]}
    level = approval_levels.level(version)
    return {'status': 'available', **{key: copy.deepcopy(version.get(key, row[key])) for key in ('subject', 'predicate')},
            **{key: copy.deepcopy(version[key]) for key in SHOWN if key in version}, 'approval': level,
            **({'approval_evidence': 'available' if version.get('approval_sources') else 'not_recorded'}
               if level == approval_levels.EXPLICIT else {})}


def _field(entry):
    """What a field of the current value rests on, and so what relabelling or splitting would record."""
    shown = {key: copy.deepcopy(entry[key]) for key in ('version', 'approval', 'sources', 'approved_by', 'approval_sources',
                                                        'standing_rule') if key in entry}
    if entry['approval'] == approval_levels.EXPLICIT:
        shown['approval_evidence'] = 'not_recorded' if entry.get('pending') else 'available'
    return shown


def _change(engine, change, readable):
    shown = {key: copy.deepcopy(change[key]) for key in ('change_id', 'action', 'claims', 'created', 'approval', 'contributor',
                                                         'writer', 'recorded_at', 'undoes', 'undone_by') if key in change}
    words = change.get('approval_sources')
    if words:
        readable = _available(engine, words) and readable
        shown |= {'approval_evidence': 'available' if _available(engine, words) else 'withdrawn',
                  'approved_by': change['approved_by'], 'approval_sources': copy.deepcopy(words)}
    return shown | ({'reason': change['reason']} if readable else {'details_withheld': True})


# Changing

def items_checked(claims, allowed):
    """The set of claims a call names, before anything is read."""
    if (not isinstance(claims, list) or not 1 <= len(claims) <= MAX_CLAIMS
            or any(not isinstance(item, dict) or not isinstance(item.get('claim_id'), str) or set(item) - allowed
                   for item in claims)):
        raise ValueError(f"claims lists 1–{MAX_CLAIMS} entries, each with a claim_id and optionally: "
                         f"{', '.join(sorted(allowed - {'claim_id'}))}.")
    if len({item['claim_id'] for item in claims}) != len(claims):
        raise ValueError('claims lists a claim twice.')


def _names(values, label, limit=64):
    if (not isinstance(values, list) or len(values) > limit or any(not isinstance(value, str) or not value for value in values)
            or len(set(values)) != len(values)):
        raise ValueError(f'{label} is a list of distinct names.')
    return values


def _authorized(engine, claims, approval, approved_by, approval_sources):
    if approval != approval_levels.EXPLICIT and any(approval_levels.held(claim) for claim in claims):
        raise PermissionError('This would change a claim the user approved, directly or under a standing rule, so it needs '
                              'their word. ' + approval_levels.CITE)
    approval_levels.verified(engine, approval, approved_by, approval_sources)


def _record(engine, state, change_id, action, claims, created, reason, approval, approved_by, approval_sources,
            recorded_at, **own):
    state.setdefault('claim_changes', {})[change_id] = {
        'change_id': change_id, 'action': action, 'claims': sorted(claims), 'created': created, 'reason': reason,
        'approval': approval, 'contributor': engine.worker_id or 'local-client', 'recorded_at': recorded_at, **own,
        'writer': provenance.current(),
        **({'approved_by': approved_by, 'approval_sources': copy.deepcopy(approval_sources)}
           if approval == approval_levels.EXPLICIT else {})}


def _supporting_fields(support):
    """sources, field_updates and approval of a version whose every field states what it rests on."""
    entries = sorted(support.items(), key=lambda item: (item[1]['version'], item[0]))
    held = [entry for _, entry in entries if entry['approval'] != approval_levels.NONE]
    top = max(held, key=lambda entry: (approval_levels.RANK[entry['approval']], entry['version']), default=None)
    stamp = approval_levels.stamp(approval_levels.NONE)
    if top:
        stamp = approval_levels.stamp(top['approval'], top.get('approved_by'), evolution_updates.gathered(
            [entry.get('approval_sources') or [] for entry in held], 'approval sources'), copy.deepcopy(top.get('standing_rule')))
    return {'sources': evolution_updates.gathered([entry['sources'] for _, entry in entries], 'sources'),
            'base_sources': [], 'field_updates': {field: copy.deepcopy(entry) for field, entry in entries}, **stamp}


def _renominate(engine, state, domains):
    for domain in sorted(domains):
        evolution_updates.renominate(engine, state, domain)


def relabel(engine, state, change_id, claims, reason, approved_by, approval_sources, recorded_at):
    approval_levels.verified(engine, approval_levels.EXPLICIT, approved_by, approval_sources)
    results, domains = [], set()
    for item in claims:
        row, claim = evolution_updates.found(engine, state, item['claim_id'])
        if not needs_relabel(claim):
            raise ValueError('A listed claim already records its sources and approval by field; there is nothing to relabel. '
                             'get_claim_history shows needs_relabel.')
        support = supported(row['versions'])[-1]
        if not support:
            raise ValueError('An earlier version of a listed claim was erased, so what its fields rested on is unknown. '
                             "Ask the user to state the value again with correct_claim.")
        words = item.get('approval_sources') or approval_sources
        approval_levels.verified(engine, approval_levels.EXPLICIT, approved_by, words)
        for entry in support.values():
            if entry.pop('pending', False):
                entry.update(sources=copy.deepcopy(words), approved_by=approved_by, approval_sources=copy.deepcopy(words))
        if not _available(engine, _bindings(support)):
            raise ValueError('A source behind an earlier version of a listed claim is withdrawn or changed, so relabelling '
                             'would hide the claim. Ask the user to state the value again with correct_claim, or leave '
                             'the claim out.')
        fields = _supporting_fields(support)
        first = _before_corrections(row['versions'])
        authors = {source['author'] for source in _checked(engine, fields['sources']) if source.get('author')}
        retained = {key: copy.deepcopy(value) for key, value in row['versions'][-1].items() if key not in evolution_updates.OWN}
        row['versions'].append({
            **retained, 'version': claim['version'] + 1, **fields, 'origin': first['origin'],
            'original_authors': sorted(authors | set(first['original_authors']) | set(claim['original_authors'])),
            'contributor': engine.worker_id or 'local-client', 'capture_method': RELABEL, 'reason': reason,
            'recorded_at': recorded_at, 'change_id': change_id, 'writer': provenance.current()})
        domains.add(row['domain'])
        results.append({'claim_id': item['claim_id'], 'version': claim['version'] + 1, 'approval': fields['approval'],
                        'fields': {field: entry['approval'] for field, entry in support.items()}})
    _record(engine, state, change_id, RELABEL, [item['claim_id'] for item in claims], [], reason, approval_levels.EXPLICIT,
            approved_by, approval_sources, recorded_at)
    _renominate(engine, state, domains)
    return {'change_id': change_id, 'action': RELABEL, 'claims': results}


def _before_corrections(versions):
    """The last version whose origin and authors no older correction had replaced."""
    index = len(versions) - 1
    while index > 0:
        source = _copied(versions, index)
        if source is not None:
            index = source
        elif 'value' in versions[index] and not needs_relabel(versions[index]):
            break
        else:
            index -= 1
    return versions[index]


def retire(engine, state, change_id, claims, reason, approval, approved_by, approval_sources, recorded_at):
    found = {item['claim_id']: evolution_updates.found(engine, state, item['claim_id']) for item in claims}
    _authorized(engine, [claim for _, claim in found.values()], approval, approved_by, approval_sources)
    before = _standing(engine, state, {row['domain'] for row, _ in found.values()})
    replaced, results, created = {}, [], []
    for item in claims:
        claim_id = item['claim_id']; row, claim = found[claim_id]
        parts = _split(engine, state, change_id, row, claim, item, recorded_at)
        created += parts
        replaced[claim_id] = [*item.get('replaced_by', []), *parts]
        settled = _settle(state, claim_id, claim, recorded_at)
        del state['claims'][claim_id]
        row['retired'] = {'change_id': change_id, 'recorded_at': recorded_at, 'replaced_by': replaced[claim_id]}
        state.setdefault('retired_claims', {})[claim_id] = row
        results.append({'claim_id': claim_id, 'status': 'retired', 'replaced_by': replaced[claim_id],
                        **({'split_into': [_part_result(engine, state, part) for part in parts]} if parts else {}),
                        **({'superseded_proposals': settled} if settled else {})})
    _check_replacements(engine, state, replaced, before)
    _record(engine, state, change_id, RETIRE, found, created, reason, approval, approved_by, approval_sources, recorded_at)
    _renominate(engine, state, {row['domain'] for row, _ in found.values()})
    return {'change_id': change_id, 'action': RETIRE, 'claims': results}


def _part_result(engine, state, claim_id):
    claim = engine._latest(state['claims'][claim_id])
    return {'claim_id': claim_id, 'predicate': claim['predicate'], 'approval': claim['approval']}


def _split(engine, state, change_id, row, claim, item, recorded_at):
    """Save each part as a claim of its own. Values, sources and approval are copied, never supplied."""
    from evolution import day, digest, name
    parts, left = item.get('split_into'), item.get('leave_out')
    if parts is None:
        if left is not None:
            raise ValueError('leave_out goes with split_into.')
        return []
    if (not isinstance(parts, list) or not 1 <= len(parts) <= MAX_PARTS or any(
            not isinstance(part, dict) or not {'predicate', 'fields'} <= set(part)
            or set(part) - {'predicate', 'fields', 'effective_from'} or not part['fields'] for part in parts)):
        raise ValueError(f'split_into lists 1–{MAX_PARTS} parts, each {{predicate, fields, effective_from (optional)}}.')
    if not isinstance(claim['value'], dict):
        raise ValueError('A claim that is a single value has no fields to split.')
    if needs_relabel(claim):
        raise ValueError('This claim rests on a correction that recorded no sources. Use relabel_claims first, so each '
                         'part keeps its own sources and approval.')
    left = _names(left or [], 'leave_out')
    named = {field for part in parts for field in _names(part['fields'], 'fields')}
    if named | set(left) != set(claim['value']) or named & set(left):
        raise ValueError("Name every field of the claim in split_into, or in leave_out if no part should keep it, and "
                         'no field the claim does not have.')
    support = supported(row['versions'])[-1]
    if support is None:
        raise ValueError('An earlier version of this claim was erased, so what each field rests on is unknown.')
    contract = (engine._active(state, row['domain']) or {}).get('contract') or {}
    ids = []
    for index, part in enumerate(parts):
        name(part['predicate']); start = day(part.get('effective_from'))
        if start and (claim.get('effective_from') or claim.get('effective_to')):
            raise ValueError('The claim already has dates, and its parts keep them.')
        entries = {field: support[field] for field in part['fields']}
        value = {field: claim['value'][field] for field in part['fields']}
        spec = contract.get('predicates', {}).get(part['predicate'])
        if spec and spec['value_type'] != 'object' and len(value) == 1:
            (field, value), = value.items()
            entries = {WHOLE: entries[field]}
        if not _available(engine, _bindings(entries)):
            raise ValueError('A source behind a part is withdrawn or changed, so that part cannot be saved.')
        fields = _supporting_fields(entries)
        part_id = 'cl-' + digest([change_id, claim['claim_id'], index])[:24]
        engine._put_claim(state, part_id, row['domain'], claim['subject'], part['predicate'], value, fields['sources'],
                          start or claim.get('effective_from'), claim.get('effective_to'), claim['origin'])
        saved = state['claims'][part_id]
        saved['split_from'] = {'claim_id': claim['claim_id'], 'version': claim['version'], 'change_id': change_id}
        # Where a source names no author, keep every author the claim had rather than drop one.
        known = [source.get('author') for source in _checked(engine, fields['sources'])]
        saved['versions'][0].update(fields, capture_method='split', recorded_at=recorded_at, writer=provenance.current(),
                                    original_authors=sorted(
            set(filter(None, known)) | (set() if all(known) else set(claim['original_authors']))))
        claim_proposals.settle_capture(state, engine._latest(saved))
        ids.append(part_id)
    return ids


def _settle(state, claim_id, claim, recorded_at):
    """End what waits on a claim leaving force: the owner's open questions about it, and unfinished repairs."""
    settled = []
    for proposal in state.get('claim_proposals', {}).values():
        if proposal['status'] == claim_proposals.WAITING and proposal.get('claim_id') == claim_id:
            proposal.update(status=claim_proposals.SUPERSEDED, settled={
                'claim_id': claim_id, 'version': claim['version'], 'recorded_at': recorded_at})
            settled.append(proposal['proposal_id'])
    for case in state.get('repairs', {}).values():
        if case['claim_id'] == claim_id and case['status'] not in (*evolution_batch.RESOLVED_REPAIRS, 'exhausted'):
            case['status'] = 'superseded'
            for job in state.get('jobs', {}).values():
                if job['inputs'].get('repair_id') == case['repair_id']:
                    evolution_batch.cancel_job(job, 'superseded')
    return settled


def _standing(engine, state, domains):
    """How readers see each claim: None in force, else why it is not."""
    seen = {}
    for domain in domains:
        matches, provisional, gaps = engine._view(state, domain)
        seen |= {claim['claim_id']: None for claim in matches}
        seen |= {claim['claim_id']: claim['reason'] for claim in provisional}
        seen |= {gap['claim_id']: gap['status'] for gap in gaps}
    return seen


def _check_replacements(engine, state, replaced, before):
    """Whatever replaces a claim must stand at least as well as the claim did, so its facts never leave force."""
    ids = {claim_id for found in replaced.values() for claim_id in found}
    if not ids <= set(state.get('claims', {})):
        raise ValueError('replaced_by names a claim that is unknown, retired, or retired by this same call.')
    after = _standing(engine, state, {state['claims'][claim_id]['domain'] for claim_id in ids})
    for claim_id, others in replaced.items():
        for reason in (after[other] for other in others):
            if reason is None or (reason != 'source_unavailable' and before[claim_id] == reason) or (
                    reason in MISFITS and before[claim_id] in MISFITS):
                continue
            raise ValueError(f'A claim that would replace this one is not in force ({reason}), so its facts would be lost. '
                             "Fix that first; new predicates must be in the domain's contract.")


def undo(engine, state, change_id, undone, claim_ids, reason, approval, approved_by, approval_sources, recorded_at):
    """Reverse a relabel or retirement. Found from the claims themselves, so it still works, with the owner's
    word, after the record of who approved the change was purged."""
    relabelled = {claim_id: row for claim_id, row in state.get('claims', {}).items()
                  if _relabelled(row, undone)}
    retired = {claim_id: row for claim_id, row in state.get('retired_claims', {}).items()
               if row['retired']['change_id'] == undone}
    record = state.get('claim_changes', {}).get(undone)
    if record and record['action'] == UNDO:
        raise ValueError('An undo is not undone. Relabel or retire the claims again instead.')
    if record and record.get('undone_by') or not (relabelled or retired):
        raise ValueError('Unknown change, or one already undone. get_claim_history lists the changes to a claim.')
    if claim_ids is not None:
        if not claim_ids or set(claim_ids) - set(relabelled) - set(retired):
            raise ValueError('claim_ids names claims this change relabelled or retired.')
        relabelled, retired = ({claim_id: row for claim_id, row in rows.items() if claim_id in claim_ids}
                               for rows in (relabelled, retired))
    parts = {claim_id: row for claim_id, row in state.get('claims', {}).items()
             if row.get('split_from', {}).get('change_id') == undone and row['split_from']['claim_id'] in retired}
    later = 'A claim in this change was changed again since, which undoing would lose. Undo or reconcile that first.'
    if (any(not _made(row['versions'][-1], undone) for row in relabelled.values())
            or any(len(row['versions']) != 1 for row in parts.values())
            or any(row.get('split_from', {}).get('change_id') == undone and row['split_from']['claim_id'] in retired
                   for row in state.get('retired_claims', {}).values())):
        raise ValueError(later)
    if any('value' not in row['versions'][-2] for row in relabelled.values()):
        raise ValueError('The version before this change was erased, so it cannot be restored.')
    touched = [engine._latest(row) for row in (*relabelled.values(), *retired.values(), *parts.values())]
    touched += [engine._latest({**row, 'versions': row['versions'][-2:-1]}) for row in relabelled.values()]
    if approval != approval_levels.EXPLICIT and (not record or record['approval'] == approval_levels.EXPLICIT):
        raise PermissionError("The user approved this change, so undoing it needs their word. " + approval_levels.CITE)
    _authorized(engine, touched, approval, approved_by, approval_sources)
    for claim_id, row in relabelled.items():
        row['versions'].append({**copy.deepcopy(row['versions'][-2]), 'version': row['versions'][-1]['version'] + 1,
                                'capture_method': UNDO, 'recorded_at': recorded_at, 'undo_of': undone, 'writer': provenance.current()})
    split = {row['split_from']['claim_id'] for row in parts.values()}
    for claim_id, row in retired.items():
        if claim_id in split and not evolution_updates.available(engine._evidence(engine._latest(row))):
            raise ValueError('A source of the claim that was split is withdrawn or changed, so restoring it would put '
                             'neither it nor its parts in force. Leave the parts as they are.')
        del state['retired_claims'][claim_id], row['retired']
        state['claims'][claim_id] = row
    for claim_id, row in parts.items():
        _settle(state, claim_id, engine._latest(row), recorded_at)
        del state['claims'][claim_id]
        row['retired'] = {'change_id': change_id, 'recorded_at': recorded_at, 'replaced_by': [row['split_from']['claim_id']]}
        state['retired_claims'][claim_id] = row
    restored = sorted([*relabelled, *retired])
    _record(engine, state, change_id, UNDO, [*restored, *parts], [], reason, approval, approved_by, approval_sources,
            recorded_at, undoes=undone)
    remaining = (any(row['retired']['change_id'] == undone for row in state.get('retired_claims', {}).values())
                 or any(_relabelled(row, undone) for row in state['claims'].values()))
    if record and not remaining:
        record['undone_by'] = change_id
    _renominate(engine, state, {claim['domain'] for claim in touched})
    return {'change_id': change_id, 'action': UNDO, 'undoes': undone, 'restored': restored, 'retired': sorted(parts)}


def _made(version, change_id):
    # An older release copies unknown keys into later versions, so the method must match too.
    return version.get('change_id') == change_id and version.get('capture_method') == RELABEL


def _relabelled(row, change_id):
    """Whether a change relabelled this claim and has not been undone for it."""
    return (any(_made(version, change_id) for version in row['versions'])
            and not any(version.get('capture_method') == UNDO and version.get('undo_of') == change_id
                        for version in row['versions']))
