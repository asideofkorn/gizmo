"""The same approval levels on decisions, domain operations and identity answers (DR-027, step 4).

These records live in the Core state and cite whole saved inputs by source ID, where claims cite lines. The
level names, approved_by and approval_sources mean what they mean on a claim (see evolution_approval).

decision    status proposed is level proposed. A decision someone stated or confirmed is explicit when it cites
            the user's saved words, and none when it rests on another source, such as a meeting transcript.
operation   a preview is proposed; executing it needs the user's explicit yes and records it.
identity    only the user's explicit answer merges two handles. A background judge's answer is none.

A standing rule covers claim changes only, so none of these can be standing.

Only trusted inputs (see source_trust) can be the user's words; checked in verified, so every path that
records approval here refuses a lower one. Readers see approval_trust, the lowest level among the words cited,
computed at read: an approval recorded before trust levels shows the level its words have now.

Records saved before levels existed are read as the level their own wording says, without a migration: a stated or
confirmed decision, an executed operation and a user's identity answer read as explicit. Nobody recorded the words
behind them, so they show approval_evidence not_recorded.
"""
import entity_domain
import source_trust
from evolution_approval import EXPLICIT, MAX_SOURCES, NONE, PROPOSED

CITE = ("Save your question and the user's answer with capture_input(trust='trusted'), then pass approved_by=<their entity handle from "
        "resolve_entity> and approval_sources=[<that input's source_id>].")


def refuse_unattended(unattended, what):
    if unattended:
        raise PermissionError(f'{what} needs the user present. An unattended connection cannot record their approval; '
                              'leave it for them.')


def checked(approved_by, approval_sources):
    """Argument shape, before anything is read."""
    if not isinstance(approved_by, str) or not approved_by.startswith('ent-'):
        raise ValueError("Name who approved this as an entity handle (ent-...) in approved_by, never 'the user'. " + CITE)
    if (not isinstance(approval_sources, list) or not 1 <= len(approval_sources) <= MAX_SOURCES
            or any(not isinstance(source, str) or not source.strip() for source in approval_sources)
            or len(set(approval_sources)) != len(approval_sources)):
        raise ValueError("Cite the saved input that holds the user's words in approval_sources, as source IDs. " + CITE)


def verified(state, approved_by, approval_sources):
    """Check the approval against the workspace and return the fields to record."""
    if entity_domain.canonical(state, approved_by) is None:
        raise ValueError('approved_by is not a known entity handle; resolve or capture the person first.')
    inputs = state.get('inputs', {})
    for source in approval_sources:
        if source not in inputs:
            raise ValueError("approval_sources cite available saved inputs only: the user's words, not a record, a "
                             "note or a withdrawn input. " + CITE)
        if inputs[source].get('coverage') == 'reference':
            raise ValueError("A saved link alone is not the user's words. " + CITE)
    source_trust.may_approve(state, approval_sources, 'This approval')
    return {'approval': EXPLICIT, 'approved_by': approved_by, 'approval_sources': list(approval_sources)}


def decision_level(row):
    return row.get('approval') or (PROPOSED if row.get('status') == 'proposed' else EXPLICIT)


def operation_level(row):
    return row.get('approval') or (EXPLICIT if row.get('executed_by') else PROPOSED)


def identity_level(row):
    return row.get('approval') or (EXPLICIT if row.get('by') == 'user' else NONE)


def shown(row, level, state):
    """The approval a reader sees, and for explicit whether the user's words can still be read."""
    fields = {'approval': level}
    if level == EXPLICIT:
        sources = row.get('approval_sources')
        fields['approval_evidence'] = ('not_recorded' if not sources else 'available' if
                                       all(source in state.get('inputs', {}) for source in sources) else 'withdrawn')
        if sources:
            fields['approval_trust'] = source_trust.lowest(source_trust.of_source(state, s) for s in sources)
        fields.update({key: row[key] for key in ('approved_by', 'approval_sources') if key in row})
    return fields


def read_event(row, state):
    """A Core record as readers see it: cited_trust (the lowest level among what it cites, computed now; the record's
    own text is an agent's and never trusted) and, for a decision, its approval."""
    row = {**row, 'cited_trust': source_trust.of_record(state, row)}
    return {**row, **shown(row, decision_level(row), state)} if row.get('kind') == 'decision' else row
