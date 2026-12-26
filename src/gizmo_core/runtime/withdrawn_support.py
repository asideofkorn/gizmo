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
withdrawn source may quote it. Records here are Core's derived records: observations and the other events, and
saved tasks (DERIVED). What a record cites is every source reference in it (refs: sources, approval_sources,
source_id), the same walk the PostgreSQL reader view uses, so both stores judge a record by the same edges.

Every reader serves from reader_view(state): the one filter. It keeps readable records in their collections and
moves affected ones to withheld_records (identity and citations only), on both stores, cached per snapshot. Which records' content stays readable is decided only in shows_content; the
fail-closed default withholds it for both affected statuses. Claims follow the same rule in query_domain: an
affected claim is listed in gaps with its support, without its value.
"""
import copy
import functools

SUPPORTED, PARTLY, WITHDRAWN = 'supported', 'partly_withdrawn', 'support_withdrawn'
RANK = {SUPPORTED: 0, PARTLY: 1, WITHDRAWN: 2}
# Derived Core records, by collection, and the fields a withheld one keeps: identity, where it sits and what it
# cites, never its text.
DERIVED = {'events': ('source_id', 'domain', 'kind', 'sources', 'approval_sources', 'superseded_by', 'supersedes'),
           'personal_tasks': ('task_id', 'source_id', 'status')}
SHOWN = {'personal_tasks': {'domain': 'tasks', 'kind': 'task'}}
RESTORE = ("Its content is withheld because it rests on withdrawn evidence. If what remains still supports the fact, "
           "save it again as a new record citing only the remaining sources. This one stays listed as affected.")


CITED, CITED_LISTS = ('source_id', 'input_id'), ('sources', 'source_ids', 'approval_sources')
TYPED, TYPED_LISTS = ('work_id', 'candidate_id', 'claim_id', 'repair_id'), ('claim_ids', 'pair')


def _walk(value, ids, lists):
    """Every string under an ids field, or directly in a lists field's list, at any depth. Visits each value once."""
    found, pending = set(), [value]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            for key, item in value.items():
                if isinstance(item, str):
                    if key in ids:
                        found.add(item)
                elif isinstance(item, list):
                    if key in lists:
                        found.update(v for v in item if isinstance(v, str))
                    pending.append(item)
                elif isinstance(item, dict):
                    pending.append(item)
        elif isinstance(value, list):
            pending.extend(item for item in value if isinstance(item, (dict, list)))
    return found


def refs(value):
    """Every source reference in a payload: source_id, input_id, sources, source_ids, approval_sources."""
    return _walk(value, CITED, CITED_LISTS)


def dependencies(value):
    """Everything a payload depends on: its source references and its typed identity edges (work, candidate,
    claim and repair IDs). The PostgreSQL reader view drops whatever reaches a denied ID through these."""
    return _walk(value, CITED + TYPED, CITED_LISTS + TYPED_LISTS)


def key_of(collection, row):
    return row.get('task_id') if collection == 'personal_tasks' else row.get('source_id')


def cited(key, row):
    """What a record rests on, in a stable order: its sources, its approval sources, then any other reference."""
    found = refs(row) - {key}
    ordered = [s for s in [*(row.get('sources') or []), *(row.get('approval_sources') or [])]
               if isinstance(s, str) and s in found]
    ordered = list(dict.fromkeys(ordered))
    return ordered + sorted(found - set(ordered))


def stub(collection, key, row):
    """A withheld record: identity and citations only."""
    return {**{field: row[field] for field in DERIVED[collection] if field in row}, 'collection': collection}


def hold(held, collection, key, row):
    """Add a record's stub to held, which has one per ID: a second record under an ID adds what it cites."""
    new = stub(collection, key, row)
    if key in held:
        new = {**held[key], 'sources': sorted((refs(held[key]) | refs(row)) - {key})}
    held[key] = new


def stubs(state):
    """Withheld records by ID: what the reader view (here or the PostgreSQL store's) moved out of its collection."""
    return getattr(state, 'withheld_records', None) or {}


def withdrawn_ids(state):
    return set(state.get('withdrawn_inputs', {})) | set(state.get('withdrawn_records', {}))


def _records(state):
    """Every derived record, readable or withheld, as (collection, key, row). An ID can come twice: an operation ID
    becomes its record's ID, and before core._refuse_taken a save could name one a task already had. Whatever cites
    such an ID rests on every record under it."""
    return [*((row.get('collection', 'events'), key, row) for key, row in stubs(state).items()),
            *((collection, key, row) for collection in DERIVED for key, row in (state.get(collection) or {}).items())]


def _signature(state, withdrawn):
    """Everything record support depends on: each record's citations and the withdrawn IDs it cites. The same
    signature gives the same answer, so it is cached on it."""
    citing = tuple(sorted((key, tuple(cited(key, row))) for _, key, row in _records(state)))
    named = {source for _, sources in citing for source in sources}
    return citing, tuple(sorted(named & set(withdrawn)))


@functools.lru_cache(maxsize=64)
def _solve(signature):
    """Every record's support as a least fixed point over the citation graph: a record is withdrawn when all it
    cites is, partly withdrawn when some of it is or rests partly on withdrawn sources. Statuses only move from
    supported towards withdrawn, so this settles within a few passes per record and costs records × citations per
    pass, whatever the shape; a ring of records citing each other, with nothing withdrawn under it, stays supported."""
    citing, withdrawn = signature
    withdrawn = set(withdrawn)
    status = {key: SUPPORTED for key, _ in citing}

    def standing(source):
        if source in withdrawn:
            return WITHDRAWN
        return status.get(source, SUPPORTED)
    changed = True
    while changed:
        changed = False
        for key, sources in citing:
            found = [standing(source) for source in sources]
            new = (SUPPORTED if all(f == SUPPORTED for f in found) else
                   WITHDRAWN if found and all(f == WITHDRAWN for f in found) else PARTLY)
            if RANK[new] > RANK[status[key]]:
                status[key], changed = new, True
    return status


def _status(state, sources, withdrawn, own=None, solved=None):
    solved = _solve(_signature(state, withdrawn)) if solved is None else solved
    gone, partly, remaining = [], [], []
    for source in sources:
        found = (WITHDRAWN if source in withdrawn else solved.get(source, SUPPORTED)) \
            if isinstance(source, str) and source != own else SUPPORTED
        (gone if found == WITHDRAWN else partly if found == PARTLY else remaining).append(source)
    if not gone and not partly:
        return SUPPORTED, gone, partly, remaining
    return (WITHDRAWN if not partly and not remaining else PARTLY), gone, partly, remaining


def _cached(state, name, key, compute):
    found = getattr(state, name, None)
    if found is not None and found[0] == key:
        return found[1]
    value = compute()
    try:
        setattr(state, name, (key, value))
    except AttributeError:  # a plain dict: no place to keep it, recompute next time
        pass
    return value


def _snapshot_key(state):
    # The withheld records' own identity, never stubs(state)'s: without any, that is a new empty dict on each call,
    # whose id would miss the cache and solve every record's support again per citation.
    held = getattr(state, 'withheld_records', None)
    return (tuple((id(state.get(c)), len(state.get(c) or {})) for c in DERIVED), id(held), len(held or {}),
            len(withdrawn_ids(state)))


def solved(state):
    """Every record's support in this snapshot, computed once per snapshot (readers ask for it per citation)."""
    return _cached(state, '_withdrawn_support', _snapshot_key(state),
                   lambda: _solve(_signature(state, withdrawn_ids(state))))


def support(state, collection, key, row, withdrawn=None, solved_=None):
    """The support of one derived record."""
    withdrawn = withdrawn_ids(state) if withdrawn is None else withdrawn
    return described(*_status(state, cited(key, row), withdrawn, own=key,
                              solved=solved(state) if solved_ is None else solved_))


def record_status(state, source_id):
    """The support status of a derived record by its ID, the worst when two share it (SUPPORTED when it is not one)."""
    if source_id in withdrawn_ids(state):
        return SUPPORTED  # withdrawn itself: the caller's own withdrawn check covers it
    rows = [(collection, (state.get(collection) or {}).get(source_id)) for collection in DERIVED]
    held = stubs(state).get(source_id)
    if held is not None:
        rows.append((held.get('collection', 'events'), held))
    return max((support(state, collection, source_id, row)['status'] for collection, row in rows if row is not None),
               key=RANK.get, default=SUPPORTED)


def of_record(state, record, withdrawn=None, solved=None):
    """The support of a Core event (observation, decision, feedback, outcome, improvement proposal)."""
    return support(state, 'events', record.get('source_id'), record, withdrawn, solved)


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
    collection = record.get('collection', 'events')
    return {**{key: record[key] for key in DERIVED[collection] if key in record}, **SHOWN.get(collection, {}),
            'affected_by_withdrawal': True, 'support': support, 'content_withheld': True, 'restore': RESTORE}


class _View(dict):
    """A reader view of a plain dict state (tests); a store snapshot is copied as itself."""


def reader_view(state):
    """The snapshot every reader serves from: readable derived records stay in their collections; affected ones
    (any support withdrawn) move to withheld_records as stubs. The PostgreSQL store has already left affected
    records out and stubbed them; a stub whose support is intact was left out for another reason and is not
    listed. Idempotent, cached per snapshot, never written back."""
    if getattr(state, 'is_reader_view', False):
        return state
    return _cached(state, '_reader_view', _snapshot_key(state), lambda: _view(state))


def share(kept, own, shell):
    """Give own, another snapshot of the very same collections as kept, the reader view and support worked out once
    for kept. shell(snapshot) makes the caller's own snapshot around the same collections."""
    view = reader_view(kept)
    mine = shell(view)
    mine.is_reader_view = True
    mine._withdrawn_support = (_snapshot_key(mine), solved(view))
    own._reader_view = (_snapshot_key(own), mine)


def _view(state):
    withdrawn = withdrawn_ids(state)
    if not withdrawn and not stubs(state):
        view = copy.copy(state) if type(state) is not dict else _View(state)
        view.withheld_records = {}
        view.is_reader_view = True
        return view
    found = _solve(_signature(state, withdrawn))
    held, kept = {}, {}
    for collection, key, row in _records(state):
        if support(state, collection, key, row, withdrawn, found)['status'] == SUPPORTED:
            if 'collection' not in row:
                kept.setdefault(collection, {})[key] = row
        else:
            if 'collection' in row:  # already a stub
                held[key] = row
            else:
                hold(held, collection, key, row)
    view = copy.copy(state) if type(state) is not dict else _View(state)
    for collection in DERIVED:
        if collection in state:
            view[collection] = kept.get(collection, {})
    view.withheld_records = held
    view.is_reader_view = True
    return view


def affected(state):
    """Affected records as readers see them, by ID (from the reader view)."""
    view = reader_view(state)
    found = solved(view)
    withdrawn = withdrawn_ids(view)
    return {key: withheld(row, support(view, row.get('collection', 'events'), key, row, withdrawn, found))
            for key, row in sorted(stubs(view).items())}


def reached(state, source_id):
    """IDs of the derived records a withdrawn source reached: those citing it, and those citing them, however far."""
    citers = {}
    for _, key, row in _records(reader_view(state)):
        for source in cited(key, row):
            citers.setdefault(source, set()).add(key)
    found, frontier = set(), [source_id]
    while frontier:
        for key in citers.get(frontier.pop(), ()):
            if key not in found:
                found.add(key)
                frontier.append(key)
    return found


def split(state, withdrawn=None):
    """Core events as readers see them: (readable events by ID, affected records by ID)."""
    view = reader_view(state)
    return view.get('events', {}), affected(view)
