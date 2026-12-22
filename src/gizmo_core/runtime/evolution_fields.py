"""Add an optional field to a predicate of a domain's contract, through the reviewed promotion path.

A field can't reach the contract through claims alone: update_claim refuses a field the contract does not
declare, and nominate_domain finds no gap until some saved claim uses it. So an agent states the field with
nominate_domain(add_fields={predicate: {field: type}}). Core builds the candidate contract itself, the active
contract with those fields added and none of them required, so every claim that fits today still fits, and
runs the same server-side preservation check the evaluation step runs. Nothing else in the contract can
change this way: no new predicate, no rename, removal, type change or required field.

The candidate then waits like any other for review_domain_change on the operator connection, which for an
added field also needs the owner's saved yes (approved_by, approval_sources). Workers, unattended and hosted
connections cannot put it in force. Nothing in storage changes shape: the candidate and the contract version
are the same records a drafted contract produces.
"""
import copy

from evolution import contract_checked, digest, field_type_checked, name, now, uses_nested_fields
import evolution_batch

CHANGE = 'add_optional_fields'
MAX_FIELDS = 8
OPEN = ('awaiting_review', 'evaluation_failed')
SHAPE = ("add_fields maps an existing predicate to the optional fields to add, each with its type, for example "
         "{\"record\": {\"source_ref\": \"string\", \"checked\": {\"type\": \"string\", \"nullable\": true}}}. Types "
         "are those a contract declares: string, number, boolean, entity, a nullable descriptor, a bounded list "
         "{\"type\": \"array\", \"items\": \"string\", \"max_items\": 8} or one closed nested object.")


def checked(add_fields):
    """Argument shape, before anything is read."""
    if not isinstance(add_fields, dict) or not add_fields:
        raise ValueError(SHAPE)
    count = 0
    for predicate, fields in add_fields.items():
        name(predicate)
        if not isinstance(fields, dict) or not fields:
            raise ValueError(SHAPE)
        for key, kind in fields.items():
            name(key)
            try:
                field_type_checked(kind)
            except ValueError as error:
                raise ValueError(f'{error} {SHAPE}') from None
            count += 1
    if count > MAX_FIELDS:
        raise ValueError(f'Propose at most {MAX_FIELDS} fields at a time.')


def proposed_contract(domain, active, add_fields):
    """The active contract with the fields added, or a refusal that says what to do instead."""
    if active is None:
        raise ValueError(f'The {domain} domain has no contract in force, so there is no predicate to add a field to. '
                         'Capture claims and call nominate_domain without add_fields to draft a first contract.')
    contract = copy.deepcopy(active['contract'])
    for predicate, fields in add_fields.items():
        spec = contract['predicates'].get(predicate)
        if spec is None:
            raise ValueError(f'The {domain} contract has no predicate {predicate!r}. add_fields only adds optional fields '
                             'to an existing predicate. For a new predicate, capture claims that use it and call '
                             'nominate_domain without add_fields.')
        if spec['value_type'] != 'object':
            raise ValueError(f'{predicate!r} holds a single {spec["value_type"]} value, not named fields. Turning it '
                             'into an object changes its type, which add_fields cannot do: capture claims in the new '
                             'shape and call nominate_domain without add_fields, so the change is drafted and reviewed.')
        existing = sorted(set(fields) & set(spec.get('fields', {})))
        if existing:
            raise ValueError(f'{predicate!r} already declares {", ".join(existing)}. add_fields never changes, renames '
                             'or removes a field; see query_domain(include_contract=True) for the declared types.')
        spec.setdefault('fields', {}).update(copy.deepcopy(fields))
        if len(spec['fields']) > 32:
            raise ValueError(f'{predicate!r} would declare more than 32 fields, the most a predicate holds.')
    return contract_checked(contract)


def nominate(engine, state, domain, reason, add_fields):
    """Save the candidate and check it at once; it waits for the owner's review."""
    if evolution_batch.active(state, domain):
        raise ValueError('A sealed batch is open for this domain and its candidate is reviewed first. Add the field '
                         'once the batch closes (get_evolution_batch shows it).')
    active = engine._active(state, domain)
    contract = proposed_contract(domain, active, add_fields)
    # The latest version number joins the identity: after a rollback, the same fields are a new proposal rather
    # than the candidate promoted (or superseded) before it.
    latest = max(int(version) for version in state['domains'][domain]['versions'])
    candidate_id = 'ec-' + digest([domain, CHANGE, active['version'], latest, add_fields])[:24]
    candidates = state.setdefault('candidates', {})
    candidate = candidates.get(candidate_id)
    if candidate and candidate['status'] == 'rejected':
        raise ValueError('The owner declined this field: ' + candidate.get('review_reason', '') + ' Propose a '
                         'different field, or ask them again with new reasons.')
    if candidate is None:
        candidate = candidates[candidate_id] = {
            'candidate_id': candidate_id, 'domain': domain, 'status': 'drafted', 'change': CHANGE,
            'added_fields': copy.deepcopy(add_fields), 'reason': reason, 'rationale': reason, 'contract': contract,
            'drafted_by': 'core', 'base_version': active['version'], 'base_contract_sha256': digest(active['contract']),
            # No claim fingerprint: an older runtime then treats the candidate as stale and never promotes it.
            'base_fingerprint': None, 'created_at': now(), 'source_bindings': []}
        if uses_nested_fields(contract):
            # The same marker a version 4 draft sets, so older runtimes refuse a nested contract they can't check.
            state['evolution_format'] = max(5, state.get('evolution_format', 1))
    validation = engine._validate_candidate(state, candidate)
    candidate.update(validation=validation, status='awaiting_review' if validation['passed'] else 'evaluation_failed')
    return copy.deepcopy(candidate) | {'next_step': NEXT_STEP if validation['passed'] else FAILED}


NEXT_STEP = ('Not in force yet: update_claim still refuses the field. Ask the owner; they approve it at the Mac with '
             'review_domain_change(candidate_id, approve=true, approved_by, approval_sources) on the operator '
             'connection, citing their saved yes. Then update_claim accepts the field on existing claims.')
FAILED = 'The check found claims this contract would lose; see validation. Nothing changed.'


def stale(engine, state, candidate):
    """Why an added-field candidate no longer applies, or None. It rests on the contract in force, not on claims."""
    active = engine._active(state, candidate['domain'])
    if (not active or active['version'] != candidate['base_version']
            or digest(active['contract']) != candidate['base_contract_sha256']):
        return ('The contract in force changed since this field was proposed. Propose it again with '
                'nominate_domain(add_fields=...).')
    return None


def supersede_others(state, domain, keep):
    """Once a contract version changes, waiting added-field candidates rest on a contract no longer in force."""
    for candidate in state.get('candidates', {}).values():
        if (candidate['domain'] == domain and candidate.get('change') == CHANGE
                and candidate['candidate_id'] != keep and candidate['status'] in OPEN):
            candidate.update(status='superseded', superseded_at=now())


def waiting_for(state, domain, predicate, fields):
    """The candidate awaiting review that would add these fields, if there is one."""
    for candidate in state.get('candidates', {}).values():
        if (candidate['domain'] == domain and candidate.get('change') == CHANGE and candidate['status'] in OPEN
                and set(fields) <= set(candidate['added_fields'].get(predicate, {}))):
            return candidate['candidate_id']
    return None


def refusal(state, domain, predicate, spec, after):
    """What update_claim says when a change names fields the predicate doesn't declare, or None."""
    if not spec or spec['value_type'] != 'object' or not isinstance(after, dict):
        return None
    undeclared = sorted(set(after) - set(spec.get('fields', {})))
    if not undeclared:
        return None
    waiting = waiting_for(state, domain, predicate, undeclared)
    if waiting:
        return (f'The {domain} contract does not declare {", ".join(undeclared)} on {predicate!r} yet. Candidate '
                f'{waiting} adds it and awaits the owner\'s review (review_domain_change on the operator connection); '
                'update this claim once it is in force.')
    return (f'The {domain} contract does not declare {", ".join(undeclared)} on {predicate!r}. To add an optional '
            f'field, propose it with nominate_domain(domain={domain!r}, add_fields={{{predicate!r}: {{<field>: <type>}}}}) '
            'on a local Gizmo connection; once the owner approves it at the Mac (review_domain_change), update_claim '
            'accepts it.')
