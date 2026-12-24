"""What a withdrawal reaches: claims, records and proposals that cite a withdrawn source, computed at read.

Withdrawing an input or a record changes nothing that cites it. Every reader instead works out, from the
citations as they are now, whether a derived record still rests on what it cited:

supported          no cited source is withdrawn.
partly_withdrawn   some cited support is withdrawn and some remains; withdrawn_sources names what is gone.
support_withdrawn  everything it cited is withdrawn: nothing it rests on is left.

A cited record counts as withdrawn when it was withdrawn itself or when its own support is all withdrawn, and as
partly withdrawn (partly_withdrawn_sources) when its own support is; so a chain of records resting on a withdrawn
input is reached however long it is: one evaluation over every record's citations, cached on them, whose cost
does not grow with how records are chained. Nothing is
stored, so a withdrawal shows at once, on both stores, and nothing can go stale.

An affected record is listed, never dropped, but its content is withheld (shows_content): text derived from a
withdrawn source may quote it. Which records' content stays readable is decided only in shows_content; the
fail-closed default withholds it for both affected statuses. Claims follow the same rule in query_domain: an
affected claim is listed in gaps with its support, without its value.
"""
import functools

SUPPORTED, PARTLY, WITHDRAWN = 'supported', 'partly_withdrawn', 'support_withdrawn'
RANK = {SUPPORTED: 0, PARTLY: 1, WITHDRAWN: 2}
# The fields an affected record keeps: identity and where it sits, never its text.
KEPT = ('source_id', 'domain', 'kind', 'sources', 'superseded_by', 'supersedes')
RESTORE = ("Its content is withheld because it rests on withdrawn evidence. If what remains still supports the fact, "
           "save it again as a new record citing only the remaining sources. This one stays listed as affected.")


def stubs(state):
    """Records the PostgreSQL reader view left out for resting on withdrawn sources (identity and citations only)."""
    return getattr(state, 'withheld_records', None) or {}


def withdrawn_ids(state):
    return set(state.get('withdrawn_inputs', {})) | set(state.get('withdrawn_records', {}))


def _signature(state, withdrawn):
    """Everything record support depends on: each record's citations and the withdrawn IDs it cites. The same
    signature gives the same answer, so it is cached on it."""
    records = {**stubs(state), **state.get('events', {})}
    cited = tuple(sorted((key, tuple(s for s in record.get('sources') or [] if isinstance(s, str)))
                         for key, record in records.items()))
    named = {source for _, sources in cited for source in sources}
    return cited, tuple(sorted(named & set(withdrawn)))


@functools.lru_cache(maxsize=64)
def _solve(signature):
    """Every record's support as a least fixed point over the citation graph: a record is withdrawn when all it
    cites is, partly withdrawn when some of it is or rests partly on withdrawn sources. Statuses only move from
    supported towards withdrawn, so this settles within a few passes per record and costs records × citations per
    pass, whatever the shape; a ring of records citing each other, with nothing withdrawn under it, stays supported."""
    cited, withdrawn = signature
    withdrawn = set(withdrawn)
    status = {key: SUPPORTED for key, _ in cited}

    def standing(source):
        if source in withdrawn:
            return WITHDRAWN
        return status.get(source, SUPPORTED)
    changed = True
    while changed:
        changed = False
        for key, sources in cited:
            found = [standing(source) for source in sources]
            new = (SUPPORTED if all(f == SUPPORTED for f in found) else
                   WITHDRAWN if found and all(f == WITHDRAWN for f in found) else PARTLY)
            if RANK[new] > RANK[status[key]]:
                status[key], changed = new, True
    return status


def _status(state, cited, withdrawn, own=None, solved=None):
    solved = _solve(_signature(state, withdrawn)) if solved is None else solved
    gone, partly, remaining = [], [], []
    for source in cited:
        found = (WITHDRAWN if source in withdrawn else solved.get(source, SUPPORTED)) \
            if isinstance(source, str) and source != own else SUPPORTED
        (gone if found == WITHDRAWN else partly if found == PARTLY else remaining).append(source)
    if not gone and not partly:
        return SUPPORTED, gone, partly, remaining
    return (WITHDRAWN if not partly and not remaining else PARTLY), gone, partly, remaining


def solved(state):
    """Every record's support in this snapshot, computed once per snapshot (readers ask for it per citation)."""
    withdrawn = withdrawn_ids(state)
    key = (id(state.get('events')), len(state.get('events', {})), len(stubs(state)), len(withdrawn))
    cached = getattr(state, '_withdrawn_support', None)
    if cached is not None and cached[0] == key:
        return cached[1]
    found = _solve(_signature(state, withdrawn))
    try:
        state._withdrawn_support = (key, found)
    except AttributeError:  # a plain dict: no place to keep it, recompute next time
        pass
    return found


def record_status(state, source_id):
    """The support status of one Core record by its ID (SUPPORTED when it is not a record at all)."""
    if source_id in withdrawn_ids(state):
        return SUPPORTED  # withdrawn itself: the caller's own withdrawn check covers it
    record = state.get('events', {}).get(source_id) or stubs(state).get(source_id)
    if record is None:
        return SUPPORTED
    return of_record(state, record, solved=solved(state))['status']


def of_record(state, record, withdrawn=None, solved=None):
    """The support of a Core record (observation, decision, feedback, outcome, improvement proposal)."""
    withdrawn = withdrawn_ids(state) if withdrawn is None else withdrawn
    return described(*_status(state, list(record.get('sources') or []), withdrawn, own=record.get('source_id'),
                              solved=solved))


def described(status, gone, partly, remaining):
    if status == SUPPORTED:
        return {'status': SUPPORTED}
    found = {'status': status, 'withdrawn_sources': list(gone), 'remaining_sources': list(remaining)}
    if partly:
        found['partly_withdrawn_sources'] = list(partly)
    return found


def of_evidence(evidence):
    """The support of a claim or a proposed change, from its checked source bindings (Evolution._sources)."""
    gone = [item['source_id'] for item in evidence if item.get('availability') == 'withdrawn']
    partly = [item['source_id'] for item in evidence if item.get('availability') == 'partly_withdrawn']
    remaining = [item['source_id'] for item in evidence if item.get('availability') == 'available']
    other = [item['source_id'] for item in evidence
             if item.get('availability') not in ('withdrawn', 'partly_withdrawn', 'available')]
    if not gone and not partly:
        return None
    found = described(WITHDRAWN if not remaining and not partly else PARTLY, gone, partly, remaining)
    if other:
        found['unavailable_sources'] = other
    return found


def shows_content(support):
    """Whether an affected record's content may be read. Fail closed: only a fully supported record's."""
    return support['status'] == SUPPORTED


def withheld(record, support):
    """An affected record as readers see it: listed with its support, content withheld."""
    return {**{key: record[key] for key in KEPT if key in record}, 'affected_by_withdrawal': True,
            'support': support, 'content_withheld': True, 'restore': RESTORE}


def split(state, withdrawn=None):
    """Core records as readers see them: (readable records by ID, affected records by ID, withheld).

    On the Git store every record is in events and this sorts them. On PostgreSQL the reader's view has already
    left affected records out of events and kept their identity and citations aside (stubs); both end the same
    way."""
    withdrawn = withdrawn_ids(state) if withdrawn is None else withdrawn
    solved = _solve(_signature(state, withdrawn))  # once for the whole read
    readable, affected = {}, {}
    for key, record in state.get('events', {}).items():
        support = of_record(state, record, withdrawn, solved)
        if shows_content(support):
            readable[key] = record
        else:
            affected[key] = withheld(record, support)
    for key, stub in stubs(state).items():
        affected.setdefault(key, withheld(stub, of_record(state, stub, withdrawn, solved)))
    return readable, affected
