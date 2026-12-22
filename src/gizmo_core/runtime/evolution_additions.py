"""Additive changes to a domain's contract, in force at once as provisional and reviewed afterwards.

A field can't reach the contract through claims alone: update_claim refuses a field the contract does not declare,
and nominate_domain finds no gap until some saved claim uses it. So an agent with write access calls
add_to_contract, with a reason and a cited source, to add either optional fields to an existing object predicate
or a new predicate. The addition is usable by the next call, with no deploy and no operator step, and it stays
provisional until it is reviewed: the contract lists it under provisional_fields or provisional_predicates, and
query_domain marks claims that use it. Before adding, the agent restates what is already there (the predicate's
fields, or the contract's predicates, provisional ones included), so it has looked; an exact duplicate is refused
and a near one needs not_same_as.

review_contract_additions records the owner's answer, several additions at once, with their saved words on an
attended connection. Confirming writes a new contract version declaring them. Rolling one back takes it out of the
contract but never touches claims: a claim that holds a value in a rolled-back field, or uses a rolled-back
predicate, keeps its value and stays readable, listed as provisional with reason rolled_back_field or
rolled_back_predicate instead of matching.

Only additions go this way. Removing, renaming, retyping or requiring a field keeps the approved route: capture
claims in the new shape, nominate_domain drafts a candidate, and an operator promotes it with review_domain_change.

Nothing in storage changes shape: each addition is a record in contract_additions, kept apart from the contract
versions, so an older runtime ignores it and reads claims that use it as provisional. An addition depends on the
source it cites: withdrawing that source takes a provisional addition out of force, as it hides a claim.
"""
import copy
import re

from evolution import contract_checked, digest, field_type_checked, name, now, text, uses_nested_fields
import evolution_approval as approval_levels

PROVISIONAL, CONFIRMED, ROLLED_BACK, SUPERSEDED = 'provisional', 'confirmed', 'rolled_back', 'superseded'
FIELD, PREDICATE = 'field', 'predicate'
MAX_FIELDS = 8
MAX_DECISIONS = 16
APPROVED_ROUTE = ('Removing, renaming, retyping or requiring a field is not additive and keeps the approved route: '
                  'capture claims in the new shape, call nominate_domain to draft a contract, and an operator promotes '
                  'it with review_domain_change.')
SHAPE = ("fields maps each new optional field to its type, for example {\"source_link\": {\"type\": \"object\", "
         "\"fields\": {\"source_id\": \"string\", \"revision\": \"string\", \"locator\": \"string\"}, \"required\": "
         "[\"source_id\", \"revision\", \"locator\"]}, \"checked\": {\"type\": \"string\", \"nullable\": true}}. Types "
         "are those a contract declares: string, number, boolean, entity, a nullable descriptor, a bounded list "
         "{\"type\": \"array\", \"items\": \"string\", \"max_items\": 8} or one closed nested object.")
PREDICATE_SHAPE = ('new_predicate is a predicate as a contract declares it, for example {"value_type": "object", '
                   '"cardinality": "one", "temporal": false, "fields": {"shelf": "string"}, "required": ["shelf"]}.')


def rows(state, domain=None, status=None):
    return [row for _, row in sorted(state.get('contract_additions', {}).items())
            if (domain is None or row['domain'] == domain) and (status is None or row['status'] == status)]


def overlaid(state, domain, version, withdrawn=frozenset()):
    """The active contract version as claims are checked against it: with the provisional additions in force.

    Returns the stored version itself when nothing applies, else a copy listing provisional additions under
    provisional_fields and provisional_predicates, and rolled-back ones under rolled_back_fields and
    rolled_back_predicates, for readers. An addition whose cited source is withdrawn is left out."""
    if version is None:
        return version
    found = [row for row in rows(state, domain) if row['status'] != CONFIRMED
             and not any(source['source_id'] in withdrawn for source in row.get('sources', []))]
    if not found:
        return version
    result = copy.deepcopy(version)
    predicates = result['contract']['predicates']
    fields, added, gone_fields, gone_predicates = {}, {}, {}, []
    for row in found:
        if row['status'] == PROVISIONAL and row['kind'] == PREDICATE:
            if row['predicate'] in predicates:
                continue  # Declared by a reviewed version since: nothing to add.
            predicates[row['predicate']] = copy.deepcopy(row['type'])
            added[row['predicate']] = public(row)
    for row in found:
        if row['status'] != PROVISIONAL or row['kind'] != FIELD:
            continue
        parent = row.get('on_addition')
        if parent and state['contract_additions'].get(parent, {}).get('status') != CONFIRMED and \
                added.get(row['predicate'], {}).get('addition_id') != parent:
            continue  # It belongs to a predicate addition that is out of force or gone, not to the name.
        spec = predicates.get(row['predicate'])
        if not spec or spec['value_type'] != 'object' or row['field'] in spec.get('fields', {}):
            continue  # Declared by a reviewed version since, or its predicate went away: nothing to add.
        spec.setdefault('fields', {})[row['field']] = copy.deepcopy(row['type'])
        fields.setdefault(row['predicate'], {})[row['field']] = public(row)
    for row in found:
        if row['status'] != ROLLED_BACK:
            continue
        spec = predicates.get(row['predicate'])
        if row['kind'] == PREDICATE and spec is None:
            gone_predicates.append(row['predicate'])
        elif row['kind'] == FIELD and spec and row['field'] not in spec.get('fields', {}):
            gone_fields.setdefault(row['predicate'], []).append(row['field'])
    gone = {row['addition_id']: public(row) | {key: row[key] for key in ('predicate', 'field', 'review_reason',
                                                                       'reviewed_at', 'approval_record') if key in row}
            for row in found if row['status'] == ROLLED_BACK}
    for key, value in (('provisional_fields', fields), ('provisional_predicates', added),
                       ('rolled_back_fields', gone_fields), ('rolled_back_predicates', sorted(set(gone_predicates))),
                       ('rolled_back_additions', gone)):
        if value:
            result[key] = value
    return result


def unsettled(state, domain):
    """Additions that are not part of a reviewed contract and still bind their name: provisional (in force or not)
    and rolled back. Confirmed ones are reviewed; superseded ones were replaced by a provisional one."""
    return [row for row in rows(state, domain) if row['status'] in (PROVISIONAL, ROLLED_BACK)]


def over_candidate(engine, state, domain, contract):
    """A drafted contract as claims would be read against it once promoted: with the provisional additions in force
    laid over it, as they are over every reviewed version until the owner reviews them. Returns a version."""
    version = {'version': None, 'contract': contract}
    if not rows(state, domain, PROVISIONAL):
        return version
    return overlaid(state, domain, version, engine._withdrawn())


def declared_by(state, domain, reviewed, contract):
    """The provisional additions a drafted contract declares although the reviewed one doesn't.

    Promoting such a draft would make them reviewed without the owner's review of them, so evaluation fails it and
    review_domain_change refuses it. Out-of-force ones count too, and so do rolled-back ones: the owner retired that
    name, and a draft can't bring it back. A draft that migrates claims out of the predicate counts as well, since
    the values would move under another name."""
    base = ((reviewed or {}).get('contract') or {}).get('predicates', {})
    drafted = (contract or {}).get('predicates', {})
    migrations = (contract or {}).get('migrations', {})
    found = []
    for row in unsettled(state, domain):
        if row['predicate'] in migrations:
            hit = True  # Moving claims out of its predicate would carry the addition under another name.
        elif row['kind'] == PREDICATE:
            hit = row['predicate'] in drafted and row['predicate'] not in base
        else:
            hit = (row['field'] in (drafted.get(row['predicate']) or {}).get('fields', {})
                   and row['field'] not in (base.get(row['predicate']) or {}).get('fields', {}))
        if hit:
            found.append({'addition_id': row['addition_id'], 'predicate': row['predicate'],
                          **({'field': row['field']} if row['field'] else {})})
    return found


DECLARED_NOTE = ('The draft declares a provisional or rolled-back addition, or migrates claims out of a predicate '
                 'that has one; they are listed under provisional_additions_declared. Only the owner\'s '
                 'review_contract_additions makes an addition part of a reviewed contract, and a rolled-back name stays '
                 'retired. Draft without them and without migrating their predicate: provisional ones stay in force, '
                 'provisional, over whichever version is promoted.')
ROLLED_BACK_WORKER_NOTE = ('rolled_back_fields and rolled_back_predicates were rolled back by the owner. Claims that '
                           'hold them stay provisional on purpose: a draft that declares one fails evaluation.')
WORKER_NOTE = ('provisional_fields and provisional_predicates are in force and wait for the owner\'s review. Claims '
               'that use them already match. Leave them out of a draft, and don\'t migrate their predicate: evaluation '
               'fails a draft that does either.')


def standing_refusal(reviewed, predicate, after):
    """Why a standing rule can't cover a claim, or None: it would hold something the reviewed contract doesn't declare.

    The owner approved the rule for the contract they had reviewed. A field or predicate outside it, whether never
    added, provisional, rolled back or out of force, is not theirs until they review it, however wide the rule."""
    spec = ((reviewed or {}).get('contract') or {}).get('predicates', {}).get(predicate)
    if spec is None:
        what = f'the predicate {predicate!r}'
    else:
        extra = sorted(set(after) - set(spec.get('fields', {}))) if isinstance(after, dict) else []
        if not extra:
            return None
        what = f'{", ".join(extra)} on {predicate!r}'
    return (f"A standing rule covers only the contract the owner has reviewed, and this claim would hold {what}, which "
            'it does not declare (never added, provisional, rolled back or out of force). A provisional addition '
            'becomes reviewed only when the owner confirms it with review_contract_additions.')


AWAITING = 'awaiting_contract_review'


def unreviewed(found, version, claim, item):
    """Whether a claim relies on an addition the owner hasn't confirmed: by the predicate and value it was saved with
    (found: the domain's unsettled rows, in force or not), or as read against version (marked)."""
    value = claim.get('value')
    if any(row['predicate'] == claim['predicate'] and (row['kind'] == PREDICATE or
                                                       (isinstance(value, dict) and row['field'] in value))
           for row in found):
        return True
    return bool(marked(version, item))


def public(row):
    return {key: copy.deepcopy(row[key]) for key in
            ('addition_id', 'type', 'reason', 'sources', 'contributor', 'added_at', 'status')}


def marked(version, claim):
    """How a claim read against the overlaid version uses provisional additions, for marking it."""
    shown = {}
    if claim['predicate'] in (version or {}).get('provisional_predicates', {}):
        shown['provisional_predicate'] = True
    fields = (version or {}).get('provisional_fields', {}).get(claim['predicate'], {})
    value = claim.get('value')
    held = sorted(set(fields) & set(value)) if isinstance(value, dict) else []
    if held:
        shown['provisional_fields'] = held
    return shown


def rolled_back(version, claim, issue):
    """The reason to show for a claim that doesn't fit because an addition it uses was rolled back, or None."""
    if issue == 'undeclared_predicate' and claim['predicate'] in (version or {}).get('rolled_back_predicates', []):
        return 'rolled_back_predicate'
    value = claim.get('value')
    fields = (version or {}).get('rolled_back_fields', {}).get(claim['predicate'], [])
    if issue == 'object_fields' and isinstance(value, dict) and set(fields) & set(value):
        return 'rolled_back_field'
    return None


def _key(field):
    key = re.sub(r'[^a-z0-9]', '', field.lower())
    return key[:-1] if key.endswith('s') and len(key) > 3 else key


def _near(left, right):
    a, b = _key(left), _key(right)
    if a == b or (min(len(a), len(b)) >= 4 and (a in b or b in a)):
        return True
    if min(len(a), len(b)) < 5 or abs(len(a) - len(b)) > 2:
        return False
    previous = list(range(len(b) + 1))  # Levenshtein distance of at most 2 counts as near.
    for i, x in enumerate(a, 1):
        current = [i]
        for j, y in enumerate(b, 1):
            current.append(min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + (x != y)))
        previous = current
    return previous[-1] <= 2


def _names(label, names):
    if not isinstance(names, list) or any(not isinstance(item, str) for item in names) or len(names) > 64:
        raise ValueError(f'{label} is a list of names.')


def checked(predicate, fields, new_predicate, reason, existing, not_same_as):
    """Argument shape, before anything is read."""
    name(predicate); text(reason)
    if (fields is None) == (new_predicate is None):
        raise ValueError('Pass fields to add optional fields to an existing predicate, or new_predicate to add a '
                         f'predicate, not both. {APPROVED_ROUTE}')
    if fields is not None:
        if not isinstance(fields, dict) or not fields:
            raise ValueError(SHAPE)
        if len(fields) > MAX_FIELDS:
            raise ValueError(f'Add at most {MAX_FIELDS} fields at a time.')
        for key, kind in fields.items():
            name(key)
            try:
                field_type_checked(kind)
            except ValueError as error:
                raise ValueError(f'{error} {SHAPE}') from None
    else:
        try:
            contract_checked({'predicates': {predicate: new_predicate}})
        except ValueError as error:
            raise ValueError(f'{error} {PREDICATE_SHAPE}') from None
    _names('existing', existing)
    _names('not_same_as', not_same_as or [])


def add(engine, state, domain, predicate, fields, new_predicate, reason, sources, existing, not_same_as):
    """Save the addition as provisional and in force. Refuses anything that isn't additive."""
    version = engine._active(state, domain)
    if version is None:
        raise ValueError(f'The {domain} domain has no contract in force, so there is nothing to add to. Capture '
                         'claims; a domain without a contract keeps every claim provisional.')
    candidate = state.get('candidates', {}).get(version.get('candidate_id'))
    if candidate and not engine._candidate_available(candidate):
        raise ValueError(f'The {domain} contract in force is withheld because sources behind it were withdrawn, so '
                         'nothing can be added to it. An operator restores a reviewed version with rollback_domain or '
                         'promotes a new one.')
    found = engine._sources(sources)
    if any(source['availability'] != 'available' for source in found):
        raise ValueError('Cite an available source for the addition: the saved words or record that show the claims '
                         'need it.')
    sources = [{key: source[key] for key in ('source_id', 'revision', 'locator')} for source in sources]
    predicates = version['contract']['predicates']
    rolled = [row for row in rows(state, domain, ROLLED_BACK) if row['predicate'] == predicate]
    if new_predicate is not None:
        return _add_predicate(engine, state, domain, version, predicate, new_predicate, reason, sources, existing,
                              not_same_as, rolled)
    spec = predicates.get(predicate)
    if spec is None:
        raise ValueError(f'The {domain} contract has no predicate {predicate!r}. To add it, pass new_predicate with '
                         'its value type, cardinality, temporal flag and fields.')
    if spec['value_type'] != 'object':
        raise ValueError(f'{predicate!r} holds a single {spec["value_type"]} value, not named fields. Turning it into '
                         f'an object changes its type. {APPROVED_ROUTE}')
    current = sorted(spec.get('fields', {}))
    provisional = set(version.get('provisional_fields', {}).get(predicate, {}))
    if sorted(set(existing)) != current:
        raise ValueError(f'{predicate!r} declares these fields now (provisional ones marked *): '
                         + (', '.join(f + ('*' if f in provisional else '') for f in current) or 'none')
                         + '. Check whether one already holds what you need, then pass them all as existing.')
    parent = version.get('provisional_predicates', {}).get(predicate, {}).get('addition_id')
    rolled = {row['field']: row for row in rolled if row['kind'] == FIELD and row.get('on_addition') == parent}
    for field in fields:
        if field in current:
            raise ValueError(f'{predicate!r} already declares {field!r}'
                             + (' (provisional).' if field in provisional else '.')
                             + f' Use it, or name the new field differently. {APPROVED_ROUTE}')
        if field in rolled:
            raise ValueError(f'{field!r} on {predicate!r} was rolled back: {rolled[field]["review_reason"]} '
                             'Ask the owner before adding it again under another name.')
        near = sorted(other for other in [*current, *(f for f in fields if f != field)]
                      if _near(field, other) and other not in (not_same_as or []))
        if near:
            raise ValueError(f'{field!r} looks like {", ".join(near)} on {predicate!r}. If one holds what you need, '
                             'use it; if they mean different things, pass them in not_same_as.')
    candidate = {**spec, 'fields': {**spec.get('fields', {}), **copy.deepcopy(fields)}}
    contract_checked({'predicates': {predicate: candidate}})  # at most 32 fields, valid descriptors
    added = [_save(engine, state, domain, version, FIELD, predicate, field, kind, reason, sources, parent)
             for field, kind in fields.items()]
    _supersede(state, domain, added)
    if any(isinstance(kind, dict) and kind.get('type') == 'object' for kind in fields.values()):
        # The same marker a version 4 draft sets, so older runtimes refuse nested fields they can't check.
        state['evolution_format'] = max(5, state.get('evolution_format', 1))
    return {'domain': domain, 'predicate': predicate, 'added': added, 'status': PROVISIONAL, 'next_step': NEXT_STEP}


def _add_predicate(engine, state, domain, version, predicate, spec, reason, sources, existing, not_same_as, rolled):
    predicates = version['contract']['predicates']
    provisional = set(version.get('provisional_predicates', {}))
    if predicate in predicates:
        raise ValueError(f'The {domain} contract already declares {predicate!r}'
                         + (' (provisional)' if predicate in provisional else '')
                         + '. To add optional fields to it, pass fields instead of new_predicate. ' + APPROVED_ROUTE)
    current = sorted(predicates)
    if sorted(set(existing)) != current:
        raise ValueError(f'The {domain} contract declares these predicates now (provisional ones marked *): '
                         + ', '.join(p + ('*' if p in provisional else '') for p in current)
                         + '. Check whether one already holds what you need, then pass them all as existing.')
    if any(row['kind'] == PREDICATE for row in rolled):
        reason_given = next(row for row in rolled if row['kind'] == PREDICATE)['review_reason']
        raise ValueError(f'{predicate!r} was rolled back: {reason_given} Ask the owner before adding it again under '
                         'another name.')
    near = sorted(other for other in current if _near(predicate, other) and other not in (not_same_as or []))
    if near:
        raise ValueError(f'{predicate!r} looks like {", ".join(near)} in the {domain} contract. If one holds what you '
                         'need, use it; if they mean different things, pass them in not_same_as.')
    contract_checked({**version['contract'], 'predicates': {**predicates, predicate: spec}})  # at most 64 predicates
    added = [_save(engine, state, domain, version, PREDICATE, predicate, None, spec, reason, sources)]
    _supersede(state, domain, added)
    if uses_nested_fields({'predicates': {predicate: spec}}):
        state['evolution_format'] = max(5, state.get('evolution_format', 1))
    return {'domain': domain, 'predicate': predicate, 'added': added, 'status': PROVISIONAL, 'next_step': NEXT_STEP}


def _save(engine, state, domain, version, kind, predicate, field, spec, reason, sources, parent=None):
    addition_id = 'ca-' + digest([domain, kind, predicate, field, version['version'], now()])[:24]
    state.setdefault('contract_additions', {})[addition_id] = {
        'addition_id': addition_id, 'kind': kind, 'domain': domain, 'predicate': predicate, 'field': field,
        'type': copy.deepcopy(spec), 'reason': reason, 'sources': copy.deepcopy(sources), 'status': PROVISIONAL,
        'contributor': engine.worker_id or 'local-client', 'unattended': engine.unattended,
        'base_version': version['version'], 'added_at': now(), **({'on_addition': parent} if parent else {})}
    return {'addition_id': addition_id, 'kind': kind, 'predicate': predicate, **({'field': field} if field else {})}


def _supersede(state, domain, added):
    """An addition with the same name that is still provisional is out of force (an in-force one was refused as a
    duplicate): the new one replaces it, so one name never has two provisional rows."""
    made = state['contract_additions']
    for item in added:
        mine = made[item['addition_id']].get('on_addition')
        for row in rows(state, domain, PROVISIONAL):
            if (row['addition_id'] != item['addition_id'] and row['kind'] == item['kind']
                    and row['predicate'] == item['predicate'] and row['field'] == item.get('field')
                    and (item['kind'] == PREDICATE or row.get('on_addition') == mine)):
                row.update(status=SUPERSEDED, superseded_by=item['addition_id'], superseded_at=now())
                # Fields made under a replaced predicate addition belong to it, not to the name: they go with it.
                for child in rows(state, domain, PROVISIONAL):
                    if child.get('on_addition') == row['addition_id']:
                        child.update(status=SUPERSEDED, superseded_by=item['addition_id'], superseded_at=now())


NEXT_STEP = ('In force now and provisional: capture_claim, update_claim and query_domain use it at once, and readers '
             'see it under provisional_fields or provisional_predicates. The owner reviews it later with '
             'review_contract_additions.')


def decisions_checked(decisions, reason, approved_by, approval_sources):
    text(reason)
    if (not isinstance(decisions, list) or not 1 <= len(decisions) <= MAX_DECISIONS
            or any(not isinstance(item, dict) or set(item) != {'addition_id', 'decision'}
                   or not isinstance(item['addition_id'], str) or item['decision'] not in ('confirm', 'roll_back')
                   for item in decisions)
            or len({item['addition_id'] for item in decisions}) != len(decisions)):
        raise ValueError(f'decisions is a list of 1-{MAX_DECISIONS} distinct {{addition_id, decision}} items, decision '
                         "'confirm' or 'roll_back'.")
    approval_levels.checked(approval_levels.EXPLICIT, approved_by, approval_sources)


def review(engine, state, decisions, reason, approved_by, approval_sources):
    """Confirm or roll back provisional additions with the owner's saved words: all of them or none."""
    approval_levels.verified(engine, approval_levels.EXPLICIT, approved_by, approval_sources)
    found = []
    for item in decisions:
        row = state.get('contract_additions', {}).get(item['addition_id'])
        if not row:
            raise ValueError(f'Unknown addition ID {item["addition_id"]!r}. discover_evolution(domain) lists '
                             'provisional additions under each contract.')
        if row['status'] != PROVISIONAL:
            raise ValueError(f'{_label(row)} was already {row["status"].replace("_", " ")}.')
        if item['decision'] == 'confirm' and {s['source_id'] for s in row.get('sources', [])} & engine._withdrawn():
            raise ValueError(f'{_label(row)} is out of force: a source it cites was withdrawn, so it cannot be '
                             'confirmed. To keep it, call add_to_contract again with the same name, citing an available '
                             'source: the new addition replaces this one and the owner reviews that. Rolling this one '
                             'back instead retires the name here for good.')
        found.append((row, item['decision']))
    domains = {}
    for row, decision in found:
        if decision == 'confirm':
            domains.setdefault(row['domain'], []).append(row)
    versions = {}
    for domain, confirmed in domains.items():
        entry = state['domains'][domain]
        contract = copy.deepcopy(entry['versions'][str(entry['active_version'])]['contract'])
        # Predicates first, so a field added to a provisional predicate has somewhere to go.
        for row in sorted(confirmed, key=lambda r: r['kind'] != PREDICATE):
            spec = contract['predicates'].get(row['predicate'])
            if row['kind'] == PREDICATE:
                if spec is not None and spec != row['type']:
                    raise ValueError(f'The {domain} contract now declares {row["predicate"]!r} differently, so the '
                                     'provisional one can only be rolled back.')
                contract['predicates'][row['predicate']] = copy.deepcopy(row['type'])
                continue
            parent = state['contract_additions'].get(row.get('on_addition') or '', {})
            if parent and parent['status'] == PROVISIONAL and parent['addition_id'] not in {r['addition_id'] for r in confirmed}:
                raise ValueError(f'{row["field"]!r} is on {row["predicate"]!r}, which is itself provisional. Confirm '
                                 'the predicate in the same review, or confirm the field later.')
            if parent and parent['status'] not in (PROVISIONAL, CONFIRMED):
                raise ValueError(f'{row["field"]!r} was made under a predicate addition that is no longer in force, so '
                                 'it can only be rolled back.')
            if not spec or spec['value_type'] != 'object':
                raise ValueError(f'The {domain} contract no longer has {row["predicate"]!r} as an object predicate, so '
                                 f'{row["field"]!r} can only be rolled back.')
            if row['field'] in spec.get('fields', {}) and spec['fields'][row['field']] != row['type']:
                raise ValueError(f'The {domain} contract now declares {row["field"]!r} with another type, so the '
                                 'provisional one can only be rolled back.')
            spec.setdefault('fields', {})[row['field']] = copy.deepcopy(row['type'])
        contract = contract_checked(contract)
        if uses_nested_fields(contract):
            state['evolution_format'] = max(5, state.get('evolution_format', 1))
        number = max(int(v) for v in entry['versions']) + 1
        ids = [row['addition_id'] for row in confirmed]
        entry['versions'][str(number)] = {
            'version': number, 'contract': contract, 'candidate_id': None, 'reason': reason, 'reviewed_at': now(),
            'authority': 'owner_addition_review', 'approval': approval_levels.EXPLICIT, 'confirmed_additions': ids}
        entry['active_version'] = number
        entry['history'].append({'action': 'confirm_additions', 'version': number, 'addition_ids': ids})
        # Who said yes is a record of its own, so withdrawing or purging their words never takes a contract
        # version out of force.
        state.setdefault('contract_approvals', {})[f'{domain}@{number}'] = {
            'domain': domain, 'version': number, 'approval': approval_levels.EXPLICIT, 'approved_by': approved_by,
            'approval_sources': copy.deepcopy(approval_sources), 'addition_ids': ids, 'recorded_at': now()}
        versions[domain] = number
    # Rolling back a provisional predicate rolls back the fields made under that addition (not others that
    # share its name), so none is left over.
    chosen = {row['addition_id'] for row, _ in found}
    for row, decision in list(found):
        if row['kind'] == PREDICATE and decision == 'roll_back':
            found.extend((other, 'roll_back') for other in rows(state, row['domain'], PROVISIONAL)
                         if other.get('on_addition') == row['addition_id'] and other['addition_id'] not in chosen)
    rolled = sorted(row['addition_id'] for row, decision in found if decision == 'roll_back')
    record = None
    if rolled:
        # Who said no is kept as who said yes is: apart, so withdrawing their words never undoes the rollback.
        record = 'rollback@' + digest(rolled)[:24]
        state.setdefault('contract_approvals', {})[record] = {
            'decision': 'roll_back', 'approval': approval_levels.EXPLICIT, 'approved_by': approved_by,
            'approval_sources': copy.deepcopy(approval_sources), 'addition_ids': rolled, 'recorded_at': now()}
    results = []
    for row, decision in found:
        status = CONFIRMED if decision == 'confirm' else ROLLED_BACK
        row.update(status=status, review_reason=reason, reviewed_at=now(), approval=approval_levels.EXPLICIT,
                   **({'version': versions[row['domain']]} if status == CONFIRMED else {'approval_record': record}))
        results.append({'addition_id': row['addition_id'], 'kind': row['kind'], 'domain': row['domain'],
                        'predicate': row['predicate'], **({'field': row['field']} if row['field'] else {}),
                        'status': status,
                        **({'version': versions[row['domain']]} if status == CONFIRMED else
                           {'claims_holding_a_value': claims_holding(engine, state, row), 'note': ROLLED_BACK_NOTE})})
    return {'additions': results, 'versions': versions, 'approval': approval_levels.EXPLICIT}


ROLLED_BACK_NOTE = ('The addition is out of the contract. No claim changed: claims that hold a value in it keep the '
                    'value, their history and their approval, and stay readable. query_domain lists them under '
                    'provisional with reason rolled_back_field or rolled_back_predicate. To bring one back into '
                    'matches, save it again without the field (or under a declared predicate) and retire the old claim '
                    'with replaced_by.')


def _label(row):
    return f'{row["field"]!r} on {row["predicate"]!r}' if row['kind'] == FIELD else f'predicate {row["predicate"]!r}'


def claims_holding(engine, state, row):
    return sum(1 for claim in engine._claims(state, row['domain']) if claim['predicate'] == row['predicate']
               and (row['kind'] == PREDICATE or (isinstance(claim['value'], dict) and row['field'] in claim['value'])))


def refusal(version, domain, predicate, spec, after):
    """What update_claim says when a change names fields the predicate doesn't declare, or None."""
    if not spec or spec['value_type'] != 'object' or not isinstance(after, dict):
        return None
    undeclared = sorted(set(after) - set(spec.get('fields', {})))
    if not undeclared:
        return None
    if set(undeclared) & set((version or {}).get('rolled_back_fields', {}).get(predicate, [])):
        return (f'This change does not fit the {domain} contract: {", ".join(undeclared)} on {predicate!r} was rolled '
                'back, so it no longer takes it. Leave it out of the change.')
    return (f'This change does not fit the {domain} contract: it does not declare {", ".join(undeclared)} on '
            f'{predicate!r}. To add an optional field, call add_to_contract(domain={domain!r}, '
            f'predicate={predicate!r}, fields=..., ...) on a local Gizmo connection after checking the fields it '
            'already has; the field is usable at once as provisional, and the owner reviews it later.')
