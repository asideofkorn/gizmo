"""Optional fields added to a reviewed predicate, in force at once as provisional and reviewed by the owner later.

A field can't reach the contract through claims alone: update_claim refuses a field the contract does not declare,
and nominate_domain finds no gap until some saved claim uses it. So an agent with write access calls
add_to_contract, with a reason and a cited source, to add optional fields to an object predicate of the reviewed
contract. The field is usable by the next call, with no deploy and no operator step, and stays provisional until
the owner reviews it: capture_claim and update_claim accept it, the contract lists it under provisional_fields as
not reviewed, and query_domain lists claims that hold it under provisional with reason provisional_field.
Before adding, the agent restates the predicate's fields (provisional ones included), so it has looked; an exact
duplicate is refused and a near one needs not_same_as.

This is deliberately the narrow form. Only fields, only on predicates the reviewed contract already declares, so an
addition has no parent and nothing cascades. New predicates, and removing, renaming, retyping or requiring a field,
keep the approved route: capture claims in the new shape, nominate_domain drafts a candidate, and an operator
promotes it with review_domain_change.

review_contract_additions records the owner's answer with their saved words on an attended connection. Confirming
writes a new contract version declaring the fields; it keeps the candidate_id of the version it extends, so it is
withheld, and purged on PostgreSQL, exactly when that version is. Rolling one back retires the name for good: a
tombstone in retired_contract_fields, keyed by domain, predicate and field, holds no source, so withdrawing or purging
anything never removes or hides it. A rollback changes no claim: claims holding the field keep their value and read
as provisional with reason rolled_back_field.

Provisional fields are kept out of authority entirely. A claim holding one, or a rolled-back one, is never in matches,
whatever its approval (Evolution._view). A field changes how a claim is labelled, never whether it takes part in its
cardinality group: it closes earlier dated claims and, in a conflict, is always the side held back, so it never takes
a claim out of matches; rolling it back or withdrawing what it cites leaves it in the group. Drafting, evaluation and
promotion never see a provisional addition: they read owner-only (owner_only, Evolution._view), with the owner's
rollbacks and nothing an agent added, so an addition can neither block nor change a promotion; promotion then
supersedes the provisional fields the draft declares, leaving claims read exactly as evaluated. No standing rule
writes such a field. Adding needs only write access and a cited source of any trust level, because it
grants nothing; only review_contract_additions, with the owner's trusted words on an attended connection, makes a
field part of a reviewed contract.

While the contract in force is withheld because sources behind it were withdrawn, adding, confirming and rolling
back all refuse. The way out is the operator's rollback_domain, which never refuses because of additions: provisional
fields waiting for the owner are superseded by it (their claims keep their values; an agent may add the field again).

A retired name follows the predicate through renames in both directions (renames(), kept apart from the versions so a
purge can't erase them), and it beats a version that declares it: claims holding it read as rolled_back_field and no
standing rule writes it, whichever version is in force.

The invariant, and where it is enforced, is in docs/EVOLUTION.md ("The invariant"): no claim matches while it
holds a field the owner hasn't reviewed, and no addition changes the standing of a claim that doesn't hold it.
"""
import copy
import re

import provenance

from evolution import contract_checked, digest, field_type_checked, name, now, text
import evolution_approval as approval_levels

PROVISIONAL, CONFIRMED, ROLLED_BACK, SUPERSEDED = 'provisional', 'confirmed', 'rolled_back', 'superseded'
MAX_FIELDS = 8
MAX_DECISIONS = 16
PROVISIONAL_FIELD = 'provisional_field'
# Reasons a claim is provisional that no contract draft resolves. Drafting reads owner-only, where only
# rolled_back_field occurs; PROVISIONAL_FIELD is listed so a reader's view never counts it as a gap either.
NOT_GAPS = (PROVISIONAL_FIELD, 'rolled_back_field')
APPROVED_ROUTE = ('Only optional fields on a predicate the reviewed contract declares are added this way. A new '
                  'predicate, or removing, renaming, retyping or requiring a field, keeps the approved route: capture '
                  'claims in the new shape, call nominate_domain to draft a contract, and an operator promotes it with '
                  'review_domain_change.')
SHAPE = ("fields maps each new optional field to its type, for example {\"source_link\": {\"type\": \"object\", "
         "\"fields\": {\"source_id\": \"string\", \"revision\": \"string\", \"locator\": \"string\"}, \"required\": "
         "[\"source_id\", \"revision\", \"locator\"]}, \"checked\": {\"type\": \"string\", \"nullable\": true}}. Types "
         "are those a contract declares: string, number, boolean, entity, a nullable descriptor, a bounded list "
         "{\"type\": \"array\", \"items\": \"string\", \"max_items\": 8} or one closed nested object.")
WITHHELD = ('The {domain} contract in force is withheld because sources behind it were withdrawn, so additions to it '
            'can be neither made nor reviewed. An operator restores a reviewed version with rollback_domain or promotes '
            'a new one.')


def rows(state, domain=None, status=None):
    return [row for _, row in sorted(state.get('contract_additions', {}).items())
            if (domain is None or row['domain'] == domain) and (status is None or row['status'] == status)]


def renames(state, domain):
    """Every (from, to) predicate rename the domain's contract versions have made: from each version's migrations and
    from contract_renames, which promotion writes and which cites no source, so a purge that scrubs a version doesn't
    erase it."""
    pairs = {(old, spec.get('predicate', old))
             for version in state.get('domains', {}).get(domain, {}).get('versions', {}).values()
             for old, spec in ((version.get('contract') or {}).get('migrations') or {}).items()}
    pairs |= {(row['from'], row['to']) for row in state.get('contract_renames', {}).values() if row['domain'] == domain}
    return {(old, new) for old, new in pairs if old != new}


def record_renames(state, domain, migrations, version):
    """At promotion: keep the draft's renames apart from the version (see renames)."""
    for old, spec in sorted((migrations or {}).items()):
        new = spec.get('predicate', old)
        if new != old:
            state.setdefault('contract_renames', {})[f'{domain}:{old}>{new}'] = {
                'domain': domain, 'from': old, 'to': new, 'version': version, 'recorded_at': now()}


def _same_predicate(pairs, predicate):
    """Every name a rename chain connects predicate to, in either direction, predicate included."""
    found, todo = {predicate}, [predicate]
    while todo:
        current = todo.pop()
        for old, new in pairs:
            for here, there in ((old, new), (new, old)):
                if here == current and there not in found:
                    found.add(there); todo.append(there)
    return found


def retired(state, domain):
    """The owner's rollbacks for a domain: {(predicate, field): tombstone}, under every name a rename chain connects
    the tombstone's predicate to, in either direction. Over-retiring is the safe side: if a name is reused for an
    unrelated predicate, the field stays retired there too."""
    own = sorted((row for row in state.get('retired_contract_fields', {}).values() if row['domain'] == domain),
                 key=lambda row: (row['predicate'], row['field']))
    if not own:
        return {}
    pairs, found = renames(state, domain), {}
    for row in own:
        for predicate in sorted(_same_predicate(pairs, row['predicate'])):
            found.setdefault((predicate, row['field']), row)
    return found


def _tombstone_key(domain, predicate, field):
    return f'{domain}:{predicate}.{field}'


def withheld(engine, state, version):
    """Whether readers are shown only a stub of this version because sources behind its candidate were withdrawn,
    or the PostgreSQL purge has already scrubbed it to one."""
    if (version or {}).get('source_status') == 'withdrawn':
        return True
    candidate = state.get('candidates', {}).get((version or {}).get('candidate_id'))
    return bool(candidate) and not engine._candidate_available(candidate)


def overlaid(state, domain, version, withdrawn=frozenset(), provisional=True):
    """The reviewed version as claims are checked against it: with the provisional fields in force laid over it.

    Returns the stored version itself when nothing applies, else a copy listing provisional fields under
    provisional_fields and the owner's rollbacks under rolled_back_fields and rolled_back_additions. A provisional
    field whose cited source is withdrawn is out of force and left out; a rollback is listed whatever happened to
    what it cited, and also where the version declares the name (the rollback wins; see rolled_back).
    provisional=False lays over only the owner's rollbacks: the view drafting, evaluation and promotion use."""
    if version is None:
        return version
    predicates = version['contract']['predicates']
    live = [row for row in (rows(state, domain, PROVISIONAL) if provisional else ())
            if not any(source['source_id'] in withdrawn for source in row['sources'])
            and (predicates.get(row['predicate']) or {}).get('value_type') == 'object'
            and row['field'] not in predicates[row['predicate']].get('fields', {})]
    gone = {key: row for key, row in retired(state, domain).items() if key[0] in predicates}
    if not live and not gone:
        return version
    result = copy.deepcopy(version)
    for row in live:
        result['contract']['predicates'][row['predicate']].setdefault('fields', {})[row['field']] = copy.deepcopy(row['type'])
        result.setdefault('provisional_fields', {}).setdefault(row['predicate'], {})[row['field']] = public(row)
    for (predicate, field), row in sorted(gone.items()):
        result.setdefault('rolled_back_fields', {}).setdefault(predicate, []).append(field)
        result.setdefault('rolled_back_additions', {})[row['addition_id']] = {
            key: row[key] for key in ('predicate', 'field', 'retired_at', 'approval_record')}
    return result


def unsettled(state, domain):
    """Names the owner hasn't settled into a reviewed contract: provisional fields, in force or not, and retired ones.
    {(predicate, field): what}."""
    found = {(row['predicate'], row['field']): row['addition_id'] for row in rows(state, domain, PROVISIONAL)}
    found.update({key: row['addition_id'] for key, row in retired(state, domain).items()})
    return found


def unsettled_types(state, domain):
    """The type each unsettled name was added with: {(predicate, field): type}. It is the same while a provisional
    field is in force, out of force and rolled back (the tombstone keeps it), so whether a claim's value fits, and so
    whether the claim takes part in its cardinality group, doesn't change with the addition's state."""
    found = {key: row['type'] for key, row in retired(state, domain).items()}
    found.update({(row['predicate'], row['field']): row['type'] for row in rows(state, domain, PROVISIONAL)})
    return found


def owner_only(state, domain, version):
    """A version (reviewed, or a draft as {'version': None, 'contract': ...}) with only the owner's rollbacks laid
    over it: what drafting, evaluation and promotion read claims against. Provisional additions are left out, so
    nothing an agent adds can change what a draft is nominated for, how it is evaluated, or what promotion
    enforces; the outcome is the one it would be without them."""
    return overlaid(state, domain, version, provisional=False)


def model_gaps(provisional):
    """The provisional claims a contract draft could resolve: not those waiting on, or holding, a field the owner
    settles."""
    return [item for item in provisional if item['reason'] not in NOT_GAPS]


def _touched(state, domain, contract):
    """Unsettled (predicate, field) names a drafted contract declares, on the predicate or on the one a migration
    maps it to, and provisional fields on a predicate it migrates away. {(predicate, field): addition_id}."""
    drafted = (contract or {}).get('predicates', {})
    migrations = (contract or {}).get('migrations', {})
    provisional = {(row['predicate'], row['field']) for row in rows(state, domain, PROVISIONAL)}
    found = {}
    for (predicate, field), addition_id in sorted(unsettled(state, domain).items()):
        target = migrations.get(predicate, {}).get('predicate')
        declared = any(field in (drafted.get(where) or {}).get('fields', {}) for where in (predicate, target) if where)
        if declared or ((predicate, field) in provisional and target and target != predicate):
            found[(predicate, field)] = addition_id
    return found


def declared_by(state, domain, reviewed, contract):
    """The rolled-back names a drafted contract would declare while the reviewed contract doesn't, which evaluation
    fails and promotion refuses: a rollback is the owner's word, and no operator draft undoes it. A provisional field a
    draft declares or migrates is no obstacle: promotion supersedes it (supersede_declared)."""
    base = ((reviewed or {}).get('contract') or {}).get('predicates', {})
    gone = retired(state, domain)
    return [{'addition_id': addition_id, 'predicate': predicate, 'field': field}
            for (predicate, field), addition_id in sorted(_touched(state, domain, contract).items())
            if (predicate, field) in gone and field not in (base.get(predicate) or {}).get('fields', {})]


def supersede_declared(state, domain, contract, version):
    """At promotion: provisional fields the promoted contract declares or migrates away are superseded by the
    operator's reviewed version, which now decides them. Claims keep their values; an agent may add a field again.
    Returns their IDs."""
    touched = _touched(state, domain, contract)
    found = []
    for row in rows(state, domain, PROVISIONAL):
        if (row['predicate'], row['field']) in touched:
            row.update(status=SUPERSEDED, superseded_by=f'review_domain_change:{version}', superseded_at=now())
            found.append(row['addition_id'])
    return found


# Every operation that changes a domain's contract version in force, its rule for additions, and the exit it keeps.
# Additions and rollbacks are keyed by (predicate, field) beside the versioned contract; a rollback applies under every
# name renames() connects its predicate to. What must always stay possible, from every reachable state: the operator
# can make a readable version the one in force with rollback_domain (the bootstrapped version has no candidate, so it
# is never withheld), and that leaves no provisional field waiting.
#   bootstrap_domain           only for a domain with no contract and no claims, so no addition or rollback exists yet.
#   review_domain_change       (promotion) refused only by declared_by: a draft declaring a rolled-back name. A
#                              provisional field the draft declares or migrates away is superseded (supersede_declared),
#                              so claims read as evaluated; evaluation read owner-only, so no addition can block or
#                              change a draft; record_renames keeps the draft's renames.
#   rollback_domain            never refused because of additions: supersede_waiting() supersedes provisional fields
#                              (claims keep their values; an agent may add the field again). Rollbacks stay in force
#                              under every connected name, even where the restored version declares the field.
#   review_contract_additions  confirm: only a provisional field in force, on a contract not withheld; the new version
#                              keeps the candidate link. Roll back: writes the tombstone. Both refuse while the contract
#                              is withheld, where the exit is rollback_domain.
# withdraw takes a provisional field out of force and blocks nothing. The PostgreSQL purge deletes the addition records
# citing what it purges and scrubs versions to a withheld stub (withheld() treats it as withheld); it never touches a
# tombstone or a recorded rename, which cite no source.
VERSION_CHANGES = ('bootstrap_domain', 'review_domain_change', 'rollback_domain', 'review_contract_additions')


def supersede_waiting(state, domain, version):
    """For rollback_domain: the provisional fields waiting for the owner are superseded, so none rides over a version
    it was never added to. Returns their IDs."""
    found = []
    for row in rows(state, domain, PROVISIONAL):
        row.update(status=SUPERSEDED, superseded_by=f'rollback_domain:{version}', superseded_at=now())
        found.append(row['addition_id'])
    return found


DECLARED_NOTE = ('The draft declares a field the owner rolled back; they are listed under provisional_additions_declared. '
                 'A rolled-back name stays retired: draft without it.')
WORKER_NOTE = ('rolled_back_fields were rolled back by the owner; claims that hold them stay provisional on purpose and '
               'are not model gaps. Never declare a rolled-back field in a draft: evaluation fails it.')


def standing_refusal(reviewed, predicate, after, gone=()):
    """Why a standing rule can't cover a claim, or None: it would hold something the reviewed contract doesn't declare.

    The owner approved the rule for the contract they had reviewed. A field outside it, whether never added,
    provisional, rolled back or out of force, is not theirs until they review it, however wide the rule. gone is
    retired(): a rolled-back name is refused even where the reviewed version declares it."""
    spec = ((reviewed or {}).get('contract') or {}).get('predicates', {}).get(predicate)
    if spec is None:
        what = f'the predicate {predicate!r}'
    else:
        extra = sorted((set(after) - set(spec.get('fields', {}))) | {field for field in after if (predicate, field) in gone}
                       ) if isinstance(after, dict) else []
        if not extra:
            return None
        what = f'{", ".join(extra)} on {predicate!r}'
    return (f"A standing rule covers only the contract the owner has reviewed, and this claim would hold {what}, which "
            'it does not declare (never added, provisional, rolled back or out of force). A provisional field becomes '
            'reviewed only when the owner confirms it with review_contract_additions.')


HELD_REFUSAL = ("The owner's approval can't rest on a field they haven't reviewed: this claim would hold {what}. "
                'Ask the owner to confirm the field first with review_contract_additions, then approve the value; or '
                'leave the field out of the approved value (on update_claim, set it to null to remove it).')


def refuse_held(engine, state, domain, predicate, value, approved=None):
    """For a claim version about to carry the owner's explicit approval: refuse if it holds a provisional or
    rolled-back field, by the predicate it is saved under or the one it reads under. No owner-approved claim then
    depends on an unreviewed field, so nothing an agent adds, nor its rollback or withdrawal, can move one.

    approved is the value the claim's previous version held under the owner's own explicit approval, if it did. A
    field it already held with the same value is the owner's earlier word, not this approval resting on an agent's
    addition, so it is not refused: an unattended addition of a name the owner's claim already uses never blocks
    the owner's later update of that claim."""
    if not isinstance(value, dict) or not (state.get('contract_additions') or state.get('retired_contract_fields')):
        return
    version = engine._active(state, domain)
    names = set(unsettled(state, domain))
    target = (((version or {}).get('contract') or {}).get('migrations') or {}).get(predicate, {}).get('predicate', predicate)
    kept = approved if isinstance(approved, dict) else {}
    hit = sorted(field for field in ({field for field in value if (predicate, field) in names or (target, field) in names}
                                     | set(value) & set((version or {}).get('provisional_fields', {}).get(target, {}))
                                     | set(value) & set((version or {}).get('rolled_back_fields', {}).get(target, [])))
                 if not (field in kept and kept[field] == value[field]))
    if hit:
        raise PermissionError(HELD_REFUSAL.format(what=f'{", ".join(hit)} on {predicate!r}'))


def unreviewed(names, version, claim, item):
    """Whether a claim relies on a name the owner hasn't settled: by the predicate and value it was saved with
    (names: unsettled()), or as read against version (marked)."""
    value = claim.get('value')
    if isinstance(value, dict) and any((claim['predicate'], field) in names for field in value):
        return True
    return bool(marked(version, item))


def only_unsettled(types, contract, claim, item):
    """Whether a claim fits the contract it is read against apart from fields that are all names the owner hasn't
    settled, each holding a value of the type it was added with (types: unsettled_types()), by the predicate the claim
    was saved with or the one it reads under. A claim that fits nothing, such as one with a value of the wrong type
    or another undeclared field, is outside every cardinality group whatever happens to the addition."""
    value = item.get('value')
    spec = ((contract or {}).get('predicates') or {}).get(item['predicate']) or {}
    if not isinstance(value, dict) or spec.get('value_type') != 'object':
        return False
    from evolution import field_value_fits, projected
    extra = set(value) - set(spec.get('fields', {}))
    for field in extra:
        kind = types.get((item['predicate'], field)) or types.get((claim['predicate'], field))
        if kind is None or not field_value_fits(value[field], kind):
            return False
    # The rest of the claim must fit, as a claim in force would.
    return bool(extra) and projected({**item, 'value': {k: v for k, v in value.items() if k not in extra}},
                                     {'predicates': {item['predicate']: spec}})[1] is None


def public(row):
    return {key: copy.deepcopy(row[key]) for key in
            ('addition_id', 'type', 'reason', 'sources', 'contributor', 'added_at', 'status', 'writer') if key in row}


def marked(version, claim):
    """Which provisional fields a claim read against the overlaid version holds, for marking it."""
    fields = (version or {}).get('provisional_fields', {}).get(claim['predicate'], {})
    value = claim.get('value')
    held = sorted(set(fields) & set(value)) if isinstance(value, dict) else []
    return {'provisional_fields': held} if held else {}


def rolled_back(version, claim, issue):
    """The reason to show for a claim that holds a rolled-back field, or None. It applies whether the version leaves
    the field out (the claim doesn't fit) or declares it (the owner's rollback wins over the declaration)."""
    value = claim.get('value')
    fields = (version or {}).get('rolled_back_fields', {}).get(claim['predicate'], [])
    if issue in (None, 'object_fields') and isinstance(value, dict) and set(fields) & set(value):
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


def checked(predicate, fields, reason, existing, not_same_as):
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
    _names('existing', existing)
    _names('not_same_as', not_same_as or [])


def add(engine, state, domain, predicate, fields, reason, sources, existing, not_same_as):
    """Save the fields as provisional and in force. Refuses anything that isn't an optional field on a reviewed
    object predicate."""
    version = engine._active(state, domain)
    if version is None:
        raise ValueError(f'The {domain} domain has no contract in force, so there is nothing to add to. Capture '
                         'claims; a domain without a contract keeps every claim provisional.')
    if withheld(engine, state, version):
        raise ValueError(WITHHELD.format(domain=domain))
    found = engine._sources(sources)
    if any(source['availability'] != 'available' for source in found):
        raise ValueError('Cite an available source for the addition: the saved words or record that show the claims '
                         'need it.')
    sources = [{key: source[key] for key in ('source_id', 'revision', 'locator')} for source in sources]
    spec = version['contract']['predicates'].get(predicate)
    if spec is None:
        raise ValueError(f'The {domain} contract has no predicate {predicate!r}. {APPROVED_ROUTE}')
    if spec['value_type'] != 'object':
        raise ValueError(f'{predicate!r} holds a single {spec["value_type"]} value, not named fields. Turning it into '
                         f'an object changes its type. {APPROVED_ROUTE}')
    current = sorted(spec.get('fields', {}))
    provisional = set(version.get('provisional_fields', {}).get(predicate, {}))
    if sorted(set(existing)) != current:
        raise ValueError(f'{predicate!r} declares these fields now (provisional ones marked *): '
                         + (', '.join(f + ('*' if f in provisional else '') for f in current) or 'none')
                         + '. Check whether one already holds what you need, then pass them all as existing.')
    gone = retired(state, domain)
    known = unsettled_types(state, domain)
    for field, kind in fields.items():
        if field in current:
            raise ValueError(f'{predicate!r} already declares {field!r}'
                             + (' (provisional).' if field in provisional else '.')
                             + f' Use it, or name the new field differently. {APPROVED_ROUTE}')
        if (predicate, field) in gone:
            raise ValueError(f'{field!r} on {predicate!r} was rolled back by the owner, which retires the name here. '
                             'Ask the owner before adding something like it under another name.')
        if (predicate, field) in known and known[(predicate, field)] != kind:
            # Out of force here. Claims may hold it, and another type would change which of them fit.
            raise ValueError(f'{field!r} on {predicate!r} was added before as {known[(predicate, field)]!r} and is out '
                             'of force because what it cites was withdrawn. Add it again with that type, or use another '
                             'name for another meaning.')
        like = sorted(other for where, other in gone if where == predicate and _near(field, other)
                      and other not in (not_same_as or []))
        if like:
            raise ValueError(f'{field!r} looks like {", ".join(like)} on {predicate!r}, which the owner rolled back. '
                             'If it means the same, ask the owner instead of adding it under another name; if it means '
                             'something different, pass the rolled-back name in not_same_as.')
        near = sorted(other for other in [*current, *(f for f in fields if f != field)]
                      if _near(field, other) and other not in (not_same_as or []))
        if near:
            raise ValueError(f'{field!r} looks like {", ".join(near)} on {predicate!r}. If one holds what you need, '
                             'use it; if they mean different things, pass them in not_same_as.')
    contract_checked({'predicates': {predicate: {**spec, 'fields': {**spec.get('fields', {}), **copy.deepcopy(fields)}}}})
    added, writer = [], provenance.current()
    for field, kind in fields.items():
        addition_id = 'ca-' + digest([domain, predicate, field, version['version'], now()])[:24]
        # A provisional field with this name can only be out of force here (one in force was refused above as a
        # duplicate). The new one replaces it, so a name never has two provisional additions.
        for old in rows(state, domain, PROVISIONAL):
            if (old['predicate'], old['field']) == (predicate, field):
                old.update(status=SUPERSEDED, superseded_by=addition_id, superseded_at=now())
        state.setdefault('contract_additions', {})[addition_id] = {
            'addition_id': addition_id, 'domain': domain, 'predicate': predicate, 'field': field,
            'type': copy.deepcopy(kind), 'reason': reason, 'sources': copy.deepcopy(sources), 'status': PROVISIONAL,
            'contributor': engine.worker_id or 'local-client', 'unattended': engine.unattended,
            'base_version': version['version'], 'added_at': now(), 'writer': writer}
        added.append({'addition_id': addition_id, 'predicate': predicate, 'field': field})
    if any(isinstance(kind, dict) and kind.get('type') == 'object' for kind in fields.values()):
        # The same marker a version 4 draft sets, so older runtimes refuse nested fields they can't check.
        state['evolution_format'] = max(5, state.get('evolution_format', 1))
    return {'domain': domain, 'predicate': predicate, 'added': added, 'status': PROVISIONAL, 'next_step': NEXT_STEP}


NEXT_STEP = ('In force now and provisional: capture_claim, update_claim and query_domain use it at once, and readers '
             'see it under provisional_fields. The owner reviews it later with review_contract_additions.')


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
    """Confirm or roll back provisional fields with the owner's saved words: all of them or none."""
    approval_levels.verified(engine, approval_levels.EXPLICIT, approved_by, approval_sources)
    found, writer, gone = [], provenance.current(), engine._withdrawn()
    for item in decisions:
        row = state.get('contract_additions', {}).get(item['addition_id'])
        if not row:
            raise ValueError(f'Unknown addition ID {item["addition_id"]!r}. discover_evolution(domain) lists '
                             'provisional fields under each contract.')
        if row['status'] != PROVISIONAL:
            raise ValueError(f'{_label(row)} was already {row["status"].replace("_", " ")}.')
        if withheld(engine, state, engine._reviewed(state, row['domain'])):
            raise ValueError(WITHHELD.format(domain=row['domain']))
        if item['decision'] == 'confirm' and any(s['source_id'] in gone for s in row['sources']):
            raise ValueError(f'{_label(row)} is out of force: a source it cites was withdrawn, so it cannot be '
                             'confirmed. To keep it, call add_to_contract again with the same name, citing an available '
                             'source: the new addition replaces this one and the owner reviews that. Rolling this one '
                             'back instead retires the name for good.')
        found.append((row, item['decision']))
    versions = {}
    # Confirming puts the field in a reviewed version, so a claim holding it may enter matches and a cardinality
    # group. That must never take out a claim already in matches: the owner would lose one silently.
    matched = {domain: {item['claim_id'] for item in engine._view(state, domain)[0]}
               for domain in {row['domain'] for row, decision in found if decision == 'confirm'}}
    for domain in sorted(matched):
        confirmed = [row for row, decision in found if decision == 'confirm' and row['domain'] == domain]
        entry = state['domains'][domain]
        base = entry['versions'][str(entry['active_version'])]
        contract = copy.deepcopy(base['contract'])
        for row in confirmed:
            spec = contract['predicates'].get(row['predicate'])
            if not spec or spec['value_type'] != 'object':
                raise ValueError(f'The {domain} contract no longer has {row["predicate"]!r} as an object predicate, so '
                                 f'{row["field"]!r} can only be rolled back.')
            if row['field'] in spec.get('fields', {}):
                raise ValueError(f'The {domain} contract now declares {row["field"]!r} on {row["predicate"]!r}, so the '
                                 'provisional one can only be rolled back.')
            spec.setdefault('fields', {})[row['field']] = copy.deepcopy(row['type'])
        contract = contract_checked(contract)
        number = max(int(v) for v in entry['versions']) + 1
        ids = [row['addition_id'] for row in confirmed]
        # The new version keeps the candidate it was drafted from, so it is withheld (and purged on PostgreSQL)
        # exactly when the version it extends would be.
        entry['versions'][str(number)] = {
            'version': number, 'contract': contract, 'candidate_id': base.get('candidate_id'), 'reason': reason,
            'reviewed_at': now(), 'authority': 'owner_addition_review', 'approval': approval_levels.EXPLICIT,
            'confirmed_additions': ids, 'extends_version': base['version']}
        entry['active_version'] = number
        entry['history'].append({'action': 'confirm_additions', 'version': number, 'addition_ids': ids})
        # Who said yes is a record of its own, so withdrawing or purging their words never takes a version out of force.
        state.setdefault('contract_approvals', {})[f'{domain}@{number}'] = {
            'domain': domain, 'version': number, 'approval': approval_levels.EXPLICIT, 'approved_by': approved_by,
            'approval_sources': copy.deepcopy(approval_sources), 'addition_ids': ids, 'recorded_at': now(),
            'writer': writer}
        versions[domain] = number
    rolled = sorted(row['addition_id'] for row, decision in found if decision == 'roll_back')
    record = None
    if rolled:
        # Who said no is kept as who said yes is: apart, so withdrawing their words never undoes the rollback.
        record = 'rollback@' + digest(rolled)[:24]
        state.setdefault('contract_approvals', {})[record] = {
            'decision': 'roll_back', 'approval': approval_levels.EXPLICIT, 'approved_by': approved_by,
            'approval_sources': copy.deepcopy(approval_sources), 'addition_ids': rolled, 'recorded_at': now(),
            'writer': writer}
    results = []
    for row, decision in found:
        status = CONFIRMED if decision == 'confirm' else ROLLED_BACK
        row.update(status=status, review_reason=reason, reviewed_at=now(), approval=approval_levels.EXPLICIT,
                   **({'version': versions[row['domain']]} if status == CONFIRMED else {}))
        if status == ROLLED_BACK:
            # The tombstone names the field and its type and nothing it cited, so no withdrawal or purge removes or hides it.
            state.setdefault('retired_contract_fields', {})[_tombstone_key(row['domain'], row['predicate'], row['field'])] = {
                'domain': row['domain'], 'predicate': row['predicate'], 'field': row['field'],
                'type': copy.deepcopy(row['type']), 'addition_id': row['addition_id'], 'retired_at': now(),
                'approval_record': record, 'writer': writer}
        results.append({'addition_id': row['addition_id'], 'domain': row['domain'], 'predicate': row['predicate'],
                        'field': row['field'], 'status': status,
                        **({'version': versions[row['domain']]} if status == CONFIRMED else
                           {'claims_holding_a_value': claims_holding(engine, state, row), 'note': ROLLED_BACK_NOTE})})
    for domain, before in sorted(matched.items()):
        # Read against the new version directly: the overlay cached for this state predates the change.
        version = overlaid(state, domain, state['domains'][domain]['versions'][str(versions[domain])], gone)
        displaced = sorted(before - {item['claim_id'] for item in engine._view(state, domain, version['contract'], version)[0]})
        if displaced:
            raise ValueError(DISPLACED.format(domain=domain, claims=', '.join(displaced)))
    return {'additions': results, 'versions': versions, 'approval': approval_levels.EXPLICIT}


DISPLACED = ('Confirming would take claims in the {domain} contract out of matches: {claims}. A claim holding the field '
             'would conflict with them once the field is reviewed. Nothing was saved. Show the owner, settle the '
             'conflict first (update_claim or retire_claims on the claim they do not want), then confirm again.')


ROLLED_BACK_NOTE = ('The field is out of the contract and its name is retired here. No claim changed: claims that hold '
                    'a value in it keep the value, their history and their approval, and stay readable. query_domain '
                    'lists them under provisional with reason rolled_back_field. To bring one back into matches, save '
                    'it again without the field and retire the old claim with replaced_by.')


def _label(row):
    return f'{row["field"]!r} on {row["predicate"]!r}'


def claims_holding(engine, state, row):
    return sum(1 for claim in engine._claims(state, row['domain']) if claim['predicate'] == row['predicate']
               and isinstance(claim['value'], dict) and row['field'] in claim['value'])


def retired_change(version, domain, predicate, fields):
    """What update_claim says when a change sets a field the owner rolled back, even where the version in force
    declares it (the rollback wins), or None."""
    hit = sorted(set(fields) & set((version or {}).get('rolled_back_fields', {}).get(predicate, [])))
    if not hit:
        return None
    return (f'This change sets {", ".join(hit)} on {predicate!r}, which the owner rolled back in the {domain} contract, '
            'so it no longer takes it. Leave it out of the change, or set it to null to remove it from the claim.')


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
