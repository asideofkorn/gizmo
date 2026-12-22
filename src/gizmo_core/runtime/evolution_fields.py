"""Provisional optional fields on a predicate of a domain's contract, reviewed by the owner afterwards.

A field can't reach the contract through claims alone: update_claim refuses a field the contract does not
declare, and nominate_domain finds no gap until some saved claim uses it. So an agent adds an optional field
to an existing object predicate with add_contract_fields, stating why. It is usable at once, as a new predicate
saved through capture_claim is, and it stays provisional until the owner reviews it: claims and the contract
list it under provisional_fields. Before adding, the agent restates the predicate's current fields (provisional
ones included), so it has looked; an exact duplicate is refused and a near one needs not_same_as.

review_contract_fields records the owner's answer, several fields at once, with their saved words on an attended
connection. Accepting writes a new contract version declaring the fields. Rejecting takes the field out: claims
that hold a value in it keep the value and stay readable, listed as provisional (reason rejected_field) instead
of matching the contract. Only additions go this way: removals, renames, type changes and required fields keep
the drafted, operator-reviewed route.

Nothing in storage changes shape: each field is a record in contract_fields, kept apart from the contract
versions, so an older runtime ignores it and reads claims that use the field as provisional.
"""
import copy
import re

from evolution import contract_checked, digest, field_type_checked, name, now, text, uses_nested_fields
import evolution_approval as approval_levels

PROVISIONAL, ACCEPTED, REJECTED = 'provisional', 'accepted', 'rejected'
MAX_FIELDS = 8
MAX_DECISIONS = 16
SHAPE = ("fields maps each new optional field to its type, for example {\"source_link\": {\"type\": \"object\", "
         "\"fields\": {\"source_id\": \"string\", \"revision\": \"string\", \"locator\": \"string\"}, \"required\": "
         "[\"source_id\", \"revision\", \"locator\"]}, \"checked\": {\"type\": \"string\", \"nullable\": true}}. Types "
         "are those a contract declares: string, number, boolean, entity, a nullable descriptor, a bounded list "
         "{\"type\": \"array\", \"items\": \"string\", \"max_items\": 8} or one closed nested object.")


def rows(state, domain=None, status=None):
    return [row for _, row in sorted(state.get('contract_fields', {}).items())
            if (domain is None or row['domain'] == domain) and (status is None or row['status'] == status)]


def overlaid(state, domain, version):
    """The active contract version as claims are checked against it: with the provisional fields added.

    Returns the stored version itself when no field is provisional or rejected, else a copy listing them under
    provisional_fields and rejected_fields for readers."""
    if version is None or not state.get('contract_fields'):
        return version
    added, rejected = rows(state, domain, PROVISIONAL), rows(state, domain, REJECTED)
    if not added and not rejected:
        return version
    result = copy.deepcopy(version)
    predicates = result['contract']['predicates']
    shown = {}
    for row in added:
        spec = predicates.get(row['predicate'])
        if not spec or spec['value_type'] != 'object' or row['field'] in spec.get('fields', {}):
            continue  # Declared by a reviewed version since, or its predicate went away: nothing to add.
        spec.setdefault('fields', {})[row['field']] = copy.deepcopy(row['type'])
        shown.setdefault(row['predicate'], {})[row['field']] = public(row)
    if shown:
        result['provisional_fields'] = shown
    gone = {}
    for row in rejected:
        spec = predicates.get(row['predicate'])
        if spec and row['field'] not in spec.get('fields', {}):
            gone.setdefault(row['predicate'], []).append(row['field'])
    if gone:
        result['rejected_fields'] = gone
    return result


def public(row):
    return {key: copy.deepcopy(row[key]) for key in ('field_id', 'type', 'reason', 'contributor', 'added_at')}


def provisional_in(version, claim):
    """Names of provisional fields a claim's value holds, for marking it."""
    fields = (version or {}).get('provisional_fields', {}).get(claim['predicate'], {})
    value = claim.get('value')
    return sorted(set(fields) & set(value)) if isinstance(value, dict) else []


def rejected_in(version, claim):
    fields = (version or {}).get('rejected_fields', {}).get(claim['predicate'], [])
    value = claim.get('value')
    return sorted(set(fields) & set(value)) if isinstance(value, dict) else []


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


def checked(predicate, fields, reason, existing_fields, not_same_as):
    """Argument shape, before anything is read."""
    name(predicate); text(reason)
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
    for label, names in (('existing_fields', existing_fields), ('not_same_as', not_same_as or [])):
        if not isinstance(names, list) or any(not isinstance(item, str) for item in names) or len(names) > 64:
            raise ValueError(f'{label} is a list of field names.')


def add(engine, state, domain, predicate, fields, reason, existing_fields, not_same_as):
    """Save the fields as provisional and in force. Refuses what isn't a new optional field on an object predicate."""
    version = engine._active(state, domain)
    if version is None:
        raise ValueError(f'The {domain} domain has no contract in force, so there is no predicate to add a field to. '
                         'Capture claims; a domain without a contract keeps every claim provisional.')
    spec = version['contract']['predicates'].get(predicate)
    if spec is None:
        raise ValueError(f'The {domain} contract has no predicate {predicate!r}. add_contract_fields adds optional '
                         'fields to an existing predicate; for a new predicate, capture claims that use it.')
    if spec['value_type'] != 'object':
        raise ValueError(f'{predicate!r} holds a single {spec["value_type"]} value, not named fields. Turning it into '
                         'an object changes its type, which goes through drafting and operator review: capture claims '
                         'in the new shape and call nominate_domain.')
    current = sorted(spec.get('fields', {}))
    provisional = set(version.get('provisional_fields', {}).get(predicate, {}))
    if sorted(set(existing_fields)) != current:
        raise ValueError(f'{predicate!r} declares these fields now (provisional ones marked *): '
                         + (', '.join(f + ('*' if f in provisional else '') for f in current) or 'none')
                         + '. Check whether one already holds what you need, then pass them all as existing_fields.')
    rejected = {row['field']: row for row in rows(state, domain, REJECTED) if row['predicate'] == predicate}
    for field in fields:
        if field in current:
            raise ValueError(f'{predicate!r} already declares {field!r}'
                             + (' (provisional).' if field in provisional else '.')
                             + " Use it, or name the new field differently. Changing a declared field's type is a "
                             'breaking change, which goes through drafting and operator review.')
        if field in rejected:
            raise ValueError(f'The owner rejected {field!r} on {predicate!r}: {rejected[field]["review_reason"]} '
                             'Ask them before adding it again under another name.')
        near = sorted(other for other in [*current, *(f for f in fields if f != field)]
                      if _near(field, other) and other not in (not_same_as or []))
        if near:
            raise ValueError(f'{field!r} looks like {", ".join(near)} on {predicate!r}. If one holds what you need, '
                             'use it; if they mean different things, pass them in not_same_as.')
    candidate = {**spec, 'fields': {**spec.get('fields', {}), **copy.deepcopy(fields)}}
    contract_checked({'predicates': {predicate: candidate}})  # at most 32 fields, valid descriptors
    added = []
    for field, kind in fields.items():
        field_id = 'cf-' + digest([domain, predicate, field, version['version'], now()])[:24]
        state.setdefault('contract_fields', {})[field_id] = {
            'field_id': field_id, 'domain': domain, 'predicate': predicate, 'field': field, 'type': copy.deepcopy(kind),
            'reason': reason, 'status': PROVISIONAL, 'contributor': engine.worker_id or 'local-client',
            'unattended': engine.unattended, 'base_version': version['version'], 'added_at': now()}
        added.append({'field_id': field_id, 'field': field})
    if any(isinstance(kind, dict) and kind.get('type') == 'object' for kind in fields.values()):
        # The same marker a version 4 draft sets, so older runtimes refuse nested fields they can't check.
        state['evolution_format'] = max(5, state.get('evolution_format', 1))
    return {'domain': domain, 'predicate': predicate, 'added': added, 'status': PROVISIONAL, 'next_step': NEXT_STEP}


NEXT_STEP = ('In force now and provisional: update_claim and capture_claim accept the fields, and readers see '
             'them under provisional_fields. The owner reviews them later with review_contract_fields.')


def decisions_checked(decisions, reason, approved_by, approval_sources):
    text(reason)
    if (not isinstance(decisions, list) or not 1 <= len(decisions) <= MAX_DECISIONS
            or any(not isinstance(item, dict) or set(item) != {'field_id', 'decision'}
                   or not isinstance(item['field_id'], str) or item['decision'] not in ('accept', 'reject')
                   for item in decisions)
            or len({item['field_id'] for item in decisions}) != len(decisions)):
        raise ValueError(f'decisions is a list of 1-{MAX_DECISIONS} distinct {{field_id, decision}} items, decision '
                         "'accept' or 'reject'.")
    approval_levels.checked(approval_levels.EXPLICIT, approved_by, approval_sources)


def review(engine, state, decisions, reason, approved_by, approval_sources):
    """Accept or reject provisional fields with the owner's saved words: all of them or none."""
    approval_levels.verified(engine, approval_levels.EXPLICIT, approved_by, approval_sources)
    found = []
    for item in decisions:
        row = state.get('contract_fields', {}).get(item['field_id'])
        if not row:
            raise ValueError(f'Unknown field ID {item["field_id"]!r}. discover_evolution(domain) lists provisional '
                             'fields under each contract.')
        if row['status'] != PROVISIONAL:
            raise ValueError(f'{row["field"]!r} was already {row["status"]}.')
        found.append((row, item['decision']))
    domains = {}
    for row, decision in found:
        if decision == 'accept':
            domains.setdefault(row['domain'], []).append(row)
    versions = {}
    for domain, accepted in domains.items():
        entry = state['domains'][domain]
        contract = copy.deepcopy(entry['versions'][str(entry['active_version'])]['contract'])
        for row in accepted:
            spec = contract['predicates'].get(row['predicate'])
            if not spec or spec['value_type'] != 'object':
                raise ValueError(f'The {domain} contract no longer has {row["predicate"]!r} as an object predicate, so '
                                 f'{row["field"]!r} can only be rejected.')
            if row['field'] in spec.get('fields', {}) and spec['fields'][row['field']] != row['type']:
                raise ValueError(f'The {domain} contract now declares {row["field"]!r} with another type, so the '
                                 'provisional one can only be rejected.')
            spec.setdefault('fields', {})[row['field']] = copy.deepcopy(row['type'])
        contract = contract_checked(contract)
        if uses_nested_fields(contract):
            state['evolution_format'] = max(5, state.get('evolution_format', 1))
        number = max(int(v) for v in entry['versions']) + 1
        ids = [row['field_id'] for row in accepted]
        entry['versions'][str(number)] = {
            'version': number, 'contract': contract, 'candidate_id': None, 'reason': reason, 'reviewed_at': now(),
            'authority': 'owner_field_review', 'approval': approval_levels.EXPLICIT, 'accepted_fields': ids}
        entry['active_version'] = number
        entry['history'].append({'action': 'accept_fields', 'version': number, 'field_ids': ids})
        # Who said yes is a record of its own, so withdrawing or purging their words never takes a contract
        # version out of force.
        state.setdefault('contract_approvals', {})[f'{domain}@{number}'] = {
            'domain': domain, 'version': number, 'approval': approval_levels.EXPLICIT, 'approved_by': approved_by,
            'approval_sources': copy.deepcopy(approval_sources), 'field_ids': ids, 'recorded_at': now()}
        versions[domain] = number
    results = []
    for row, decision in found:
        status = ACCEPTED if decision == 'accept' else REJECTED
        row.update(status=status, review_reason=reason, reviewed_at=now(), approval=approval_levels.EXPLICIT,
                   **({'version': versions[row['domain']]} if status == ACCEPTED else {}))
        results.append({'field_id': row['field_id'], 'domain': row['domain'], 'predicate': row['predicate'],
                        'field': row['field'], 'status': status,
                        **({'version': versions[row['domain']]} if status == ACCEPTED else
                           {'claims_holding_a_value': claims_holding(engine, state, row), 'note': REJECTED_NOTE})})
    return {'fields': results, 'versions': versions, 'approval': approval_levels.EXPLICIT}


REJECTED_NOTE = ('The field is out of the contract. Claims that hold a value in it keep the value and stay readable: '
                 'query_domain lists them under provisional with reason rejected_field. To bring one back into '
                 'matches, save it again without the field and retire the old claim with replaced_by.')


def claims_holding(engine, state, row):
    return sum(1 for claim in engine._claims(state, row['domain'])
               if claim['predicate'] == row['predicate'] and isinstance(claim['value'], dict)
               and row['field'] in claim['value'])


def refusal(version, domain, predicate, spec, after):
    """What update_claim says when a change names fields the predicate doesn't declare, or None."""
    if not spec or spec['value_type'] != 'object' or not isinstance(after, dict):
        return None
    undeclared = sorted(set(after) - set(spec.get('fields', {})))
    if not undeclared:
        return None
    if set(undeclared) & set((version or {}).get('rejected_fields', {}).get(predicate, [])):
        return (f'This change does not fit the {domain} contract: the owner rejected {", ".join(undeclared)} on '
                f'{predicate!r}, so it no longer takes it. Leave it out of the change.')
    return (f'This change does not fit the {domain} contract: it does not declare {", ".join(undeclared)} on '
            f'{predicate!r}. To add an optional field, '
            f'call add_contract_fields(domain={domain!r}, predicate={predicate!r}, ...) on a local Gizmo connection '
            'after checking the fields it already has; the field is usable at once as provisional, and the owner '
            'reviews it later.')
