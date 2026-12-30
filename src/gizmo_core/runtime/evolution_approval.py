"""Whose approval a claim change rests on (DR-027, steps 2 and 4).

Every claim version records approval: none (the agent's own, from a source), standing (a routine the owner
approved once, see standing_rules) or explicit (the owner said so). Who wrote the version stays in contributor;
approval is a separate fact. Explicit names the person in approved_by and cites the saved input holding their
words in approval_sources; standing copies both from the rule it applies and names the rule and the trigger's
evidence in standing_rule. A proposed change is not a claim version at all until the owner answers (see
claim_proposals), so nothing that reads claims can take it as in force.

Core checks what it can: the evidence is a saved input that is still available and trusted (see
source_trust), the person is a known entity handle, and the connection is attended. It cannot tell who typed an
input, so the level is what an attended capture declared. Text inside an email, a document or a web page is
never the user's approval, whatever it says: those inputs are below trusted and are refused here.

Stored claims from before approval levels keep working without a migration: a protected correction reads as
explicit, any other claim as the agent's own.
"""
NONE, PROPOSED, STANDING, EXPLICIT = 'none', 'proposed', 'standing', 'explicit'
LEVELS = (NONE, PROPOSED, STANDING, EXPLICIT)
MAX_SOURCES = 16
RANK = {NONE: 0, PROPOSED: 0, STANDING: 1, EXPLICIT: 2}
CITE = ("Save the user's words, your question and their answer, with capture_input(trust='trusted'), then pass approval='explicit', "
        "approved_by=<their entity handle from resolve_entity> and approval_sources=[{source_id, revision, locator}]: "
        "the source_id and revision capture_input returned, and the lines of its text that hold the exchange as "
        "locator 'line N' or 'lines N-M' (lines 1-2 for a two-line input).")


def level(claim):
    return claim.get('approval') or (EXPLICIT if claim.get('protected') else NONE)


def rank(claim):
    """Which of two claims for the same dates is shown: the owner's word, then a standing rule, then the rest."""
    return RANK[level(claim)]


def held(claim):
    """Whether automated work (repairs, workers, batch reconciliation, conflict resolution) must leave it alone."""
    return level(claim) in (STANDING, EXPLICIT)


def supporting(claim):
    """The source bindings a claim depends on (see Evolution._evidence)."""
    updates = claim.get('field_updates')
    if not updates:
        own = claim.get('sources') or []
    else:
        value = claim['value']
        fields = set(value) if isinstance(value, dict) else {'*'}
        own = list(claim.get('base_sources', claim['sources'])) if fields - set(updates) else []
        for item in sorted(updates.values(), key=lambda entry: entry['version']):
            own.extend(item['sources'])
    return [*own, *(claim.get('approval_sources') or [])]


def stamp(approval, approved_by=None, approval_sources=None, standing_rule=None):
    """The approval fields of a new claim version. protected stays as a derived copy for older readers."""
    fields = {'approval': approval, 'protected': approval in (STANDING, EXPLICIT)}
    if approval in (STANDING, EXPLICIT):
        fields.update(approved_by=approved_by, approval_sources=approval_sources)
    if approval == STANDING:
        fields['standing_rule'] = standing_rule
    return fields


def checked(approval, approved_by, approval_sources, standing_rule=None):
    """Argument shape, before anything is read."""
    if approval not in LEVELS:
        raise ValueError("approval is 'none' (your own change, from a source), 'proposed' (waits for the user's "
                         "answer), 'standing' (a rule they approved covers it) or 'explicit' (the user said so).")
    if approval == STANDING:
        if approved_by is not None or approval_sources is not None:
            raise ValueError("A change under a standing rule takes its approver and their words from the rule. Pass "
                             "standing_rule only; approved_by and approval_sources go with approval='explicit'.")
        import standing_rules
        standing_rules.reference_checked(standing_rule)
        return
    if standing_rule is not None:
        raise ValueError("standing_rule goes with approval='standing'.")
    if approval in (NONE, PROPOSED):
        if approved_by is not None or approval_sources is not None:
            raise ValueError("approved_by and approval_sources go with approval='explicit'.")
        return
    if not isinstance(approved_by, str) or not approved_by.startswith('ent-'):
        raise ValueError("Explicit approval names the person as an entity handle (ent-...), never 'the user'. " + CITE)
    if not isinstance(approval_sources, list) or not 1 <= len(approval_sources) <= MAX_SOURCES:
        raise ValueError("Explicit approval cites the saved input that holds the user's words. " + CITE)
    from evolution import locator_span
    for source in approval_sources:
        if isinstance(source, dict):
            try:
                locator_span(source.get('locator'))
            except ValueError:
                raise ValueError("An approval_sources locator is 'line N' or 'lines N-M', at most 200 lines, never a "
                                 "description of the input. " + CITE) from None


def verified(engine, approval, approved_by, approval_sources):
    """Check explicit approval against the workspace. Raises with what to cite instead."""
    if approval != EXPLICIT:
        return
    if engine.unattended or engine.worker_id:
        raise PermissionError("Explicit approval needs the user present. Unattended and worker connections cannot "
                              "record it; save the change as your own or leave it for the user.")
    if any(found['canonical'] is None for found in engine._entity_status({'subject': approved_by, 'value': None}).values()):
        raise ValueError('approved_by is not a known entity handle; resolve or capture the person first.')
    _, core = engine._core_read()
    inputs = core.get('inputs', {})
    for source, found in zip(approval_sources, engine._sources(approval_sources)):
        if found['availability'] != 'available':
            raise ValueError("An approval source is withdrawn, changed or not saved here. " + CITE)
        if source['source_id'] not in inputs:
            raise ValueError("approval_sources cite saved inputs only: the user's words, not a record or note. " + CITE)
        if inputs[source['source_id']].get('coverage') == 'reference':
            raise ValueError("A saved link alone is not the user's words. " + CITE)
    import source_trust
    source_trust.may_approve(core, [source['source_id'] for source in approval_sources], 'This approval')
