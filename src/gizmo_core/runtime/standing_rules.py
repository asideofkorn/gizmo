"""Standing rules: a routine the owner approved once (DR-027, step 4).

A rule names a scope (one domain, its predicates and, where given, the fields, subjects and new values it
covers), a trigger in plain words and the evidence each use must cite. Only the owner's explicit word, from an
attended connection, creates or removes one. Its reach is claim changes and nothing else, so it cannot cover an
irreversible or outside-world action: sending, submitting, deleting or merging identities.

Using a rule is not the owner speaking again. Core checks what it can: the rule is in force, the change is
inside its scope, and every kind of evidence it requires is cited as a saved source of the required type that
has not moved this claim before. It cannot check that the evidence shows the trigger happened; the evidence is
recorded on the claim so that anyone can. Because those checks need nobody present, an unattended run may use a
rule, though it can neither create nor remove one.

Trust levels (see source_trust). The user's words behind a rule must be trusted, checked when it is
created and again at every use, so a rule whose words were saved before levels existed, or at a lower level,
stops applying and discover lists it as needs_confirmation. Each evidence item records min_trust, the lowest
level an input or record may have to count as that evidence. It defaults to trusted; only the user's
words creating or confirming the rule can lower it, for a rule whose trigger is an email or a document. An
evidence item saved before levels existed has no min_trust: evidence_minimum decides how that reads, in one
place. confirm_standing_rule records the user's fresh words for an existing rule and its evidence minimums
without recreating it. The latest confirmation's words must carry approval for the rule to be in force; the
rule rests on every set of its words, so withdrawing any ends it, and claims it moves cite them all (at most
MAX_SOURCES in total).

Rules live in the evolution state beside the claims they govern, one record each. Ending a rule never changes
a claim: claims made under it keep their value and level and show the rule's status when read.
"""
import copy
import json

import provenance
from typing import get_args

import entity_domain
import evolution_approval as approval_levels
import source_trust

ACTIVE, REMOVED, REPLACED = 'active', 'removed', 'replaced'
# Shown, never stored: a rule whose words are below trusted is not in force until the user confirms it.
NEEDS_CONFIRMATION = 'needs_confirmation'
ACTIONS = ('update_claim', 'capture_claim')
# Records that report something. A decision is the owner's own word, never evidence that a trigger happened.
RECORD_KINDS = ('observation', 'outcome', 'feedback')
WHOLE = '*'
MAX_ACTIVE = 64
MAX_LISTED = 16
OUTSIDE = ("A standing rule covers claim changes only (update_claim, capture_claim). It never covers an action that "
           "cannot be undone or that reaches outside this workspace, such as sending, submitting, deleting or "
           "merging identities: ask the user about each of those.")
USE = ("A change inside a rule's scope needs no new question: pass approval='standing' and standing_rule={rule_id, "
       "evidence: {<name>: {source_id, revision, locator}}} to update_claim or capture_claim, with each evidence item "
       "also in sources. A rule approves only those claim changes, whatever its text says. Outside its scope, or "
       "without its evidence, ask the user or save the change with approval='proposed'.")


def _names(values, label, check=None):
    from evolution import text
    if not isinstance(values, list) or not 1 <= len(values) <= MAX_LISTED:
        raise ValueError(f'{label} is a list of 1–{MAX_LISTED} entries.')
    for value in values:
        check(value) if check else text(value, label, 300)
    if len(set(values)) != len(values):
        raise ValueError(f'{label} lists an entry twice.')
    return list(values)


def checked(domain, predicates, trigger, evidence, fields=None, subjects=None, values=None, actions=None):
    """The rule's scope, trigger and evidence, validated before anything is read."""
    from evolution import domain_name, name, text
    from core import InputType
    if actions is None:
        actions = list(ACTIONS)
    if not isinstance(actions, list) or not actions or any(action not in ACTIONS for action in actions):
        raise ValueError(OUTSIDE)
    domain_name(domain)
    text(trigger, 'trigger', 600)
    scope = {'actions': sorted(set(actions)), 'predicates': _names(predicates, 'predicates', name)}
    if fields is not None:
        scope['fields'] = _names(fields, 'fields', name)
    if subjects is not None:
        scope['subjects'] = _names(subjects, 'subjects')
    if values is not None:
        if not isinstance(values, dict) or not 1 <= len(values) <= MAX_LISTED:
            raise ValueError("values maps a field, or '*' for a single-value claim, to the new values the rule allows.")
        for field, allowed in values.items():
            if field != WHOLE:
                name(field)
                if fields is not None and field not in fields:
                    raise ValueError("values names a field outside the rule's fields.")
            if (not isinstance(allowed, list) or not 1 <= len(allowed) <= 64
                    or any(type(value) not in (str, int, float, bool) for value in allowed)):
                raise ValueError('Each entry in values lists 1–64 strings, numbers or booleans.')
        if WHOLE in values and (len(values) > 1 or fields is not None):
            raise ValueError("'*' is for a single-value claim, which has no other fields.")
        scope['values'] = copy.deepcopy(values)
    if not isinstance(evidence, list) or not 1 <= len(evidence) <= 8:
        raise ValueError('evidence lists the 1–8 things each use of the rule must cite.')
    required = []
    for item in evidence:
        if (not isinstance(item, dict) or not {'name', 'description'} <= set(item)
                or set(item) - {'name', 'description', 'input_types', 'record_kinds', 'author', 'min_trust'}):
            raise ValueError('Each evidence item has a name, a description, input_types and/or record_kinds, and '
                             'optionally the author an input must have and min_trust, the lowest trust level it may '
                             f"have ({', '.join(source_trust.LEVELS)}; default {source_trust.APPROVAL}).")
        name(item['name']); text(item['description'], 'evidence description', 400)
        accepted = {'input_types': get_args(InputType), 'record_kinds': RECORD_KINDS}
        if not any(item.get(key) for key in accepted):
            raise ValueError('Say which saved sources count as this evidence, in input_types or record_kinds.')
        for key, known in accepted.items():
            if key in item and (not isinstance(item[key], list) or not item[key] or any(v not in known for v in item[key])):
                raise ValueError(f"{key} is a list drawn from: {', '.join(known)}.")
        if 'author' in item:
            text(item['author'], 'evidence author', 200)
            if item.get('record_kinds'):
                raise ValueError('Only saved inputs have an author; leave out record_kinds or author.')
        item = copy.deepcopy(item)
        item['min_trust'] = source_trust.checked(item.get('min_trust', source_trust.APPROVAL), 'min_trust')
        _record_minimum(item)
        required.append(item)
    if len({item['name'] for item in required}) != len(required):
        raise ValueError('Each evidence item needs its own name.')
    rule = {'domain': domain, 'scope': scope, 'trigger': trigger, 'evidence': required}
    if len(json.dumps(rule, allow_nan=False)) > 12000:
        raise ValueError('The rule is too large.')
    return rule


MAX_CONFIRMATIONS = 3


def _record_minimum(item):
    """A record is an agent's text, so as evidence it is untrusted (source_trust.of_source); an item that accepts
    records must say so, or no record could ever satisfy it."""
    if item.get('record_kinds') and item['min_trust'] != source_trust.UNTRUSTED:
        raise ValueError(f"Evidence '{item['name']}' accepts records, which an agent writes, so its min_trust must be "
                         "untrusted. To require the user's or a known source's own words, name input_types instead.")


def reference_checked(reference):
    if (not isinstance(reference, dict) or set(reference) != {'rule_id', 'evidence'}
            or not isinstance(reference['rule_id'], str) or not isinstance(reference['evidence'], dict)
            or not reference['evidence'] or any(not isinstance(item, dict) for item in reference['evidence'].values())):
        raise ValueError("approval='standing' needs standing_rule={rule_id, evidence: {<name>: {source_id, revision, "
                         "locator}}}. discover lists the rules in force and the evidence each requires.")


# How an evidence item saved before trust levels reads. Fail closed: as trusted. Change only this to keep
# older rules accepting the evidence they were written for.
LEGACY_EVIDENCE_MINIMUM = source_trust.APPROVAL


def evidence_minimum(item):
    """The lowest trust level this evidence item accepts. The only place a missing min_trust is interpreted."""
    level = item.get('min_trust')
    return level if source_trust.known(level) else LEGACY_EVIDENCE_MINIMUM


def unrecorded_minimums(rule):
    return [item['name'] for item in rule['evidence'] if not source_trust.known(item.get('min_trust'))]


def words(rule):
    """Who approved the rule last and with which words: the latest confirmation, else its creation. These must
    carry approval now for the rule to be in force."""
    latest = (rule.get('confirmations') or [None])[-1]
    source = latest or rule
    return source['approved_by'], source['approval_sources']


def all_words(rule):
    """Every set of the user's words that ever established the rule: its creation and each confirmation. The rule
    rests on all of them, so withdrawing any one ends it, and claims it moves cite them all."""
    found = []
    for source in [*rule['approval_sources'], *(s for c in rule.get('confirmations', []) for s in c['approval_sources'])]:
        if source not in found:
            found.append(source)
    return found


def recorded(reference):
    return copy.deepcopy(reference)


def _fits_contract(engine, state, rule):
    """A rule for a registered domain names real predicates and fields, so a typo cannot pass for a safe scope."""
    # The reviewed contract: a provisional addition is not the owner's until they review it, so no rule names it.
    contract = (engine._reviewed(state, rule['domain']) or {}).get('contract')
    if not contract:
        return
    declared = contract['predicates']
    if any(predicate not in declared for predicate in rule['scope']['predicates']):
        raise ValueError("The domain's contract declares no such predicate. See query_domain(include_contract=True).")
    known = set().union(*(declared[predicate].get('fields', {}) for predicate in rule['scope']['predicates']))
    named = set(rule['scope'].get('fields', [])) | set(rule['scope'].get('values', {})) - {WHOLE}
    if named - known:
        raise ValueError("The domain's contract declares no such field for these predicates.")


def create(engine, state, rule_id, rule, approved_by, approval_sources, replaces, recorded_at):
    approval_levels.verified(engine, approval_levels.EXPLICIT, approved_by, approval_sources)
    _fits_contract(engine, state, rule)
    subjects = [subject for subject in rule['scope'].get('subjects', []) if subject.startswith('ent-')]
    if any(row['canonical'] is None for row in engine._entity_status({'subject': '', 'value': subjects}).values()):
        raise ValueError('Unknown entity handle in subjects; resolve or capture the entity first.')
    rules = state.setdefault('standing_rules', {})
    words = {'approved_by': approved_by, 'approval_sources': copy.deepcopy(approval_sources)}
    lineage = []
    if replaces is not None:
        old = _active(rules, replaces)
        if old['domain'] != rule['domain']:
            raise ValueError('A rule replaces one in its own domain.')
        lineage = [replaces, *old.get('lineage', [])]
        old.update(status=REPLACED, replaced_by=rule_id, ended={'recorded_at': recorded_at, **copy.deepcopy(words)})
    if sum(row['status'] == ACTIVE for row in rules.values()) >= MAX_ACTIVE:
        raise ValueError(f'At most {MAX_ACTIVE} standing rules are in force at once; remove one first.')
    rules[rule_id] = {'rule_id': rule_id, **copy.deepcopy(rule), 'status': ACTIVE, 'approval': approval_levels.EXPLICIT,
                      **words, 'contributor': engine.worker_id or 'local-client', 'recorded_at': recorded_at, 'writer': provenance.current(),
                      **({'lineage': lineage} if lineage else {})}
    return {'rule_id': rule_id, 'domain': rule['domain'], 'status': ACTIVE, 'approval': approval_levels.EXPLICIT,
            **({'replaced': replaces} if replaces else {})}


def remove(engine, state, rule_id, reason, approved_by, approval_sources, recorded_at):
    approval_levels.verified(engine, approval_levels.EXPLICIT, approved_by, approval_sources)
    rule = _active(state.get('standing_rules', {}), rule_id)
    rule.update(status=REMOVED, ended={'recorded_at': recorded_at, 'reason': reason, 'approved_by': approved_by,
                                       'approval_sources': copy.deepcopy(approval_sources)})
    kept = sum(engine._latest(row).get('standing_rule', {}).get('rule_id') == rule_id
               for row in state.get('claims', {}).values())
    return {'rule_id': rule_id, 'domain': rule['domain'], 'status': REMOVED, 'claims_kept': kept}


def confirm(engine, state, rule_id, minimums, approved_by, approval_sources, recorded_at):
    """The user's fresh words for a rule in force or needing confirmation, and optionally new evidence minimums.
    Every evidence item comes out with a recorded min_trust: the one given, else the one it had, else trusted."""
    approval_levels.verified(engine, approval_levels.EXPLICIT, approved_by, approval_sources)
    rule = _active(state.get('standing_rules', {}), rule_id)
    # Confirming never undoes a withdrawal: a rule whose words are gone has ended; create a new one.
    if status(engine, state, rule_id) not in ('in_force', NEEDS_CONFIRMATION):
        raise ValueError(f"Standing rule {rule_id} has ended: words it rests on were withdrawn or changed. It cannot be "
                         "confirmed back; read the rule to the user and create a new one if they want it.")
    # Claims the rule moves cite all of its words, and a claim cites at most MAX_SOURCES approval sources.
    if len({tuple(sorted(s.items())) for s in [*all_words(rule), *approval_sources]}) > approval_levels.MAX_SOURCES:
        raise ValueError(f"With these words standing rule {rule_id} would rest on more than "
                         f"{approval_levels.MAX_SOURCES} saved inputs, more than a claim can cite. Cite fewer, or "
                         "replace it with create_standing_rule(replaces=...).")
    if len(rule.get('confirmations', [])) >= MAX_CONFIRMATIONS:
        raise ValueError(f"Standing rule {rule_id} was confirmed {MAX_CONFIRMATIONS} times; replace it with "
                         "create_standing_rule(replaces=...) instead.")
    names = {item['name'] for item in rule['evidence']}
    if set(minimums) - names:
        raise ValueError(f"evidence_minimums names evidence this rule does not have; it has: {', '.join(sorted(names))}.")
    for item in rule['evidence']:
        item['min_trust'] = minimums.get(item['name'], item.get('min_trust') if source_trust.known(item.get('min_trust'))
                                         else source_trust.APPROVAL)
        _record_minimum(item)
    settled = {item['name']: item['min_trust'] for item in rule['evidence']}
    rule.setdefault('confirmations', []).append({'recorded_at': recorded_at, 'approved_by': approved_by,
                                                 'approval_sources': copy.deepcopy(approval_sources),
                                                 'evidence_minimums': settled, 'writer': provenance.current()})
    return {'rule_id': rule_id, 'domain': rule['domain'], 'status': status(engine, state, rule_id),
            'evidence_minimums': settled, 'approval': approval_levels.EXPLICIT}


def _active(rules, rule_id):
    rule = rules.get(rule_id)
    if not rule:
        raise ValueError('Unknown standing rule. Use a rule_id that discover lists.')
    if rule['status'] != ACTIVE:
        raise ValueError(f"This standing rule was {rule['status']} and is no longer in force.")
    return rule


def _words_available(engine, rule):
    bindings = all_words(rule)
    return all(found['availability'] == 'available' for start in range(0, len(bindings), 16)
               for found in engine._sources(bindings[start:start + 16]))


def _words_approve(engine, rule):
    """Whether the words behind the rule can carry approval now (source_trust.approves, the one check)."""
    _, core = engine._core_read()
    return all(source_trust.approves(core, source['source_id']) for source in words(rule)[1])


def status(engine, state, rule_id):
    """How a claim made under a rule shows it. unavailable: the user's words behind the rule are gone.
    needs_confirmation: they are below trusted, so the rule is not in force until the user confirms it."""
    rule = state.get('standing_rules', {}).get(rule_id)
    if not rule:
        return 'unavailable'
    if rule['status'] != ACTIVE:
        return rule['status']
    if not _words_available(engine, rule):
        return 'unavailable'
    return 'in_force' if _words_approve(engine, rule) else NEEDS_CONFIRMATION


def _restore(rule_id):
    return (f"To restore standing rule {rule_id}, read it back to the user and ask whether it still stands; save "
            "their answer with capture_input(trust='trusted') and call confirm_standing_rule(rule_id="
            f"'{rule_id}', approved_by=<their handle>, approval_sources=[<that input>]). Until then ask the user, or "
            "save the change with approval='proposed'.")


def _subject(core, subject):
    return entity_domain.canonical(core, subject) or subject


def _type_of(core, source_id, required):
    row = core.get('inputs', {}).get(source_id)
    if row:
        return (row.get('type') in required.get('input_types', []) and row.get('coverage') != 'reference'
                and ('author' not in required or row.get('author') == required['author']))
    row = core.get('events', {}).get(source_id)
    return bool(row) and row.get('kind') in required.get('record_kinds', [])


def applied(engine, state, reference, action, claim, after, fields, sources):
    """The rule in force that covers this change, or a refusal naming what does not fit."""
    from evolution import digest, projected
    rule = _active(state.get('standing_rules', {}), reference['rule_id'])
    if not _words_available(engine, rule):
        raise ValueError("The user's words behind this standing rule are withdrawn or changed, so it is not in force.")
    if not _words_approve(engine, rule):
        _, core = engine._core_read()
        level = source_trust.of_bindings(core, words(rule)[1])
        raise PermissionError(f"Standing rule {rule['rule_id']} stopped applying: the words it rests on are {level}, "
                              "not trusted words the user wrote. " + _restore(rule['rule_id']))
    scope, outside = rule['scope'], "This change is outside the standing rule's scope"
    ask = " Ask the user, or save it with approval='proposed'."
    active = engine._active(state, claim['domain'])
    predicate = projected({**claim, 'value': after}, (active or {}).get('contract'))[0]['predicate']
    _, core = engine._core_read()
    if claim['domain'] != rule['domain'] or predicate not in scope['predicates']:
        raise PermissionError(f'{outside}: it covers another domain or predicate.{ask}')
    reviewed = engine._reviewed(state, claim['domain'])
    if reviewed is not None:
        import evolution_additions
        reviewed_as = projected({**claim, 'value': after}, reviewed['contract'])[0]
        unreviewed = evolution_additions.standing_refusal(reviewed, reviewed_as['predicate'], reviewed_as['value'],
                                                          evolution_additions.retired(state, claim['domain']))
        if unreviewed:
            raise PermissionError(f'{unreviewed}{ask}')
    if action not in scope['actions']:
        raise PermissionError(f'{outside}: it does not cover this tool.{ask}')
    if 'subjects' in scope and _subject(core, claim['subject']) not in {_subject(core, s) for s in scope['subjects']}:
        raise PermissionError(f'{outside}: it does not cover this subject.{ask}')
    if 'fields' in scope and set(fields) - set(scope['fields']):
        raise PermissionError(f'{outside}: it does not cover every field this changes.{ask}')
    limits = scope.get('values', {})
    if limits and (WHOLE in limits) == isinstance(after, dict):
        raise PermissionError(f'{outside}: it limits new values this claim has no place for.{ask}')
    for field, allowed in limits.items():
        if field in fields:
            new = after if field == WHOLE else after.get(field)
            if digest(new) not in {digest(value) for value in allowed}:
                raise PermissionError(f'{outside}: it does not allow this new value.{ask}')
        elif action == 'capture_claim':
            raise PermissionError(f'{outside}: the new claim leaves out a field whose values the rule limits.{ask}')
    if approval_levels.level(claim) == approval_levels.STANDING:
        previous = claim.get('standing_rule', {}).get('rule_id')
        if previous not in (rule['rule_id'], *rule.get('lineage', [])):
            raise PermissionError('This claim was set under another standing rule. A later event under that rule, or '
                                  f'the user, may change it.{ask}')
    _evidence(engine, core, rule, reference['evidence'], sources)
    _unused(engine, state, core, rule, reference['evidence'], claim)
    return {**rule, 'approved_by': words(rule)[0], 'approval_sources': all_words(rule)}


def _evidence(engine, core, rule, given, sources):
    required = {item['name']: item for item in rule['evidence']}
    if set(given) != set(required):
        raise ValueError("Cite each evidence item the standing rule names, and no other (see discover's "
                         "standing_rules). Save what shows the event with capture_input and cite it, or ask the user.")
    spoken = {source['source_id'] for source in [*rule['approval_sources'],
                                                  *(s for c in rule.get('confirmations', []) for s in c['approval_sources'])]}
    bindings = [given[key] for key in sorted(given)]
    for key, binding, found in zip(sorted(given), bindings, engine._sources(bindings)):
        if binding not in sources:
            raise ValueError('List each evidence item in sources too, so the claim depends on it.')
        if found['availability'] != 'available':
            raise ValueError('An evidence item is withdrawn, changed or not saved here.')
        if binding['source_id'] in spoken:
            raise ValueError("The words that created the rule are not evidence that its trigger happened.")
        if not _type_of(core, binding['source_id'], required[key]):
            raise ValueError('An evidence item is not a saved source of the type or author the rule requires.')
        level, minimum = source_trust.of_source(core, binding['source_id']), evidence_minimum(required[key])
        if not source_trust.at_least(level, minimum):
            unrecorded = '' if source_trust.known(required[key].get('min_trust')) else (
                ' This rule was saved before trust levels, so its evidence reads as needing trusted.')
            raise PermissionError(
                f"Evidence '{key}' for standing rule {rule['rule_id']} is {level}; the rule accepts {minimum} or "
                f"higher.{unrecorded} If the user wants this rule to accept {level} evidence for '{key}', ask them "
                f"and record their own words with confirm_standing_rule(rule_id='{rule['rule_id']}', "
                f"evidence_minimums={{'{key}': '{level}'}}, ...). Otherwise ask the user, or save the change with "
                "approval='proposed'.")


def _unused(engine, state, core, rule, given, claim):
    """Each event moves a claim once: the same evidence cannot apply the rule to one subject's predicate twice."""
    rules = {rule['rule_id'], *rule.get('lineage', [])}
    events = {tuple(sorted(binding.items())) for binding in given.values()}
    for row in [*state.get('claims', {}).values(), *state.get('retired_claims', {}).values()]:
        if row['domain'] != claim['domain']:
            continue
        for version in row['versions']:
            used = version.get('standing_rule') or {}
            if used.get('rule_id') not in rules:
                continue
            place = (version.get('subject', row['subject']), version.get('predicate', row['predicate']))
            if ((_subject(core, place[0]), place[1]) == (_subject(core, claim['subject']), claim['predicate'])
                    and events == {tuple(sorted(binding.items())) for binding in used['evidence'].values()}):
                raise ValueError('This evidence already applied the rule to this claim. A rule applies once for each '
                                 'event; cite the evidence of the new one.')


def listed(engine, state, domain=None, ended=False):
    """Rules for readers: those in force and those that need the user's confirmation, or every rule with its
    status. Withheld when the user's words are gone."""
    rows = []
    for rule_id, rule in sorted(state.get('standing_rules', {}).items()):
        if domain is not None and rule['domain'] != domain:
            continue
        if not _words_available(engine, rule):
            if ended:
                rows.append({'rule_id': rule_id, 'domain': rule['domain'], 'status': 'unavailable', 'details_withheld': True})
            continue
        shown = status(engine, state, rule_id)
        if ended or shown in ('in_force', NEEDS_CONFIRMATION):
            row = {**copy.deepcopy(rule), 'status': shown}
            unrecorded = unrecorded_minimums(rule)
            if shown == NEEDS_CONFIRMATION:
                row['confirm'] = _restore(rule_id)
            if unrecorded and rule['status'] == ACTIVE:
                row['evidence_minimum_not_recorded'] = {'evidence': unrecorded, 'reads_as': LEGACY_EVIDENCE_MINIMUM,
                                                        'confirm': "confirm_standing_rule(evidence_minimums=...)"}
            rows.append(row)
    return rows
