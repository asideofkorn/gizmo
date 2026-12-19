"""Whose approval a claim change rests on (DR-027, step 2).

Every claim version records approval: none (the agent's own, from a source), proposed, standing or explicit
(the owner said so). Who wrote the version stays in contributor; approval is a separate fact. Explicit names
the person in approved_by and cites the saved input holding their words in approval_sources.

Core checks what it can: the evidence is a saved input that is still available, the person is a known entity
handle, and the connection is attended. It cannot tell whose words an input holds, so it records the input's
author and the app that saved it without judging them. Text inside an email, a document or a web page is never
the owner's approval, whatever it says.

Stored claims from before approval levels keep working without a migration: a protected correction reads as
explicit, any other claim as the agent's own.
"""
NONE, PROPOSED, STANDING, EXPLICIT = 'none', 'proposed', 'standing', 'explicit'
LEVELS = (NONE, PROPOSED, STANDING, EXPLICIT)
MAX_SOURCES = 16
NOT_YET = {
    PROPOSED: 'A claim is not saved as proposed yet. Ask the user, then record their answer with '
              "approval='explicit', or save the change as your own (approval='none').",
    STANDING: "Standing rules are not stored yet, so a change cannot rest on one. Ask the user and record their "
              "answer with approval='explicit'.",
}
CITE = ("Save the user's words, your question and their answer, with capture_input, then pass approval='explicit', "
        "approved_by=<their entity handle from resolve_entity> and approval_sources=[{source_id, revision, locator}].")


def level(claim):
    return claim.get('approval') or (EXPLICIT if claim.get('protected') else NONE)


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


def stamp(approval, approved_by=None, approval_sources=None):
    """The approval fields of a new claim version. protected stays as a derived copy for older readers."""
    fields = {'approval': approval, 'protected': approval in (STANDING, EXPLICIT)}
    if approval == EXPLICIT:
        fields.update(approved_by=approved_by, approval_sources=approval_sources)
    return fields


def checked(approval, approved_by, approval_sources):
    """Argument shape, before anything is read."""
    if approval not in LEVELS:
        raise ValueError("approval is 'none' (your own change, from a source) or 'explicit' (the user said so).")
    if approval in NOT_YET:
        raise ValueError(NOT_YET[approval])
    if approval == NONE:
        if approved_by is not None or approval_sources is not None:
            raise ValueError("approved_by and approval_sources go with approval='explicit'.")
        return
    if not isinstance(approved_by, str) or not approved_by.startswith('ent-'):
        raise ValueError("Explicit approval names the person as an entity handle (ent-...), never 'the user'. " + CITE)
    if not isinstance(approval_sources, list) or not 1 <= len(approval_sources) <= MAX_SOURCES:
        raise ValueError("Explicit approval cites the saved input that holds the user's words. " + CITE)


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
