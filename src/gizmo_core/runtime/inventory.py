"""Validate and query inventory snapshots. Mutations return a new snapshot."""
import argparse
from copy import deepcopy
from datetime import date, datetime
import json
import math
from pathlib import Path
import re
import unicodedata

TABLES = ('items', 'locations', 'loans', 'tasks')
KINDS = {'place', 'storage', 'vehicle', 'site'}
NON_TRANSFER_TASKS = {'locate', 'process'}
DIRECTIONS = {'pickup', 'drop-off', 'return', 'relocate'} | NON_TRANSFER_TASKS
LIFECYCLES = {'active', 'discarded', 'donated', 'sold', 'retired'}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8'))


def load(folder):
    state = {}
    core = [folder / f'{table}.json' for table in TABLES] + [folder / 'movements.jsonl']
    require(all(path.is_file() for path in core), 'Inventory is not active: canonical files are missing')
    for table in (*TABLES, 'observations'):
        path = folder / f'{table}.json'
        if table == 'observations' and not path.exists():
            continue
        document = read_json(path)
        require(document['schema_version'] == 1, f'{table}: unsupported schema version')
        state[table] = document['records']
    for ledger in ('movements', 'corrections'):
        path = folder / f'{ledger}.jsonl'
        if ledger == 'movements' or path.exists():
            state[ledger] = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]
    return state


def keyed(records):
    result = {}
    for record in records:
        key = record['id']
        require(isinstance(key, str) and re.fullmatch(r'[a-z0-9][a-z0-9-]*', key),
                f'Invalid ID: {key}')
        require(key not in result, f'Duplicate ID: {key}')
        result[key] = record
    return result


def normalize(text):
    text = unicodedata.normalize('NFKD', text.casefold())
    text = ''.join(char for char in text if not unicodedata.combining(char))
    return ' '.join(re.findall(r'[^\W_]+', text))


def resolve(records, query, *, context=None, include_archived=False):
    """Return all best matches ordered by ID. Only a unique match resolves."""
    query = normalize(query)
    if not query:
        return []
    ranked = []
    for key, row in records.items():
        if not include_archived and row.get('lifecycle', 'active') != 'active':
            continue
        if context and any(row.get(field) != value for field, value in context.items()):
            continue
        names = [normalize(name) for name in [row['name'], *row.get('aliases', [])]]
        words = set(' '.join([*names, normalize(row.get('description', ''))]).split())
        if query == normalize(key):
            ranked.append((0, key))
        elif query in names:
            ranked.append((1, key))
        elif set(query.split()) <= words:
            ranked.append((2, key))
    best = min((rank for rank, _ in ranked), default=None)
    return sorted(key for rank, key in ranked if rank == best)


def people_records(personal):
    # Some graph records have no index entry. Verify IDs against canonical files.
    people = {}
    for file in sorted((personal / 'people').glob('*.json')):
        row = read_json(file)
        if row.get('id') == file.stem and isinstance(row.get('name'), str):
            people[file.stem] = row
    return people


def effective_location(items, item_id):
    seen = set()
    current = item_id
    while True:
        require(current not in seen, f'Containment cycle at {current}')
        seen.add(current)
        require(current in items, f'Missing item {current}')
        location = items[current]['location']
        if location['kind'] != 'container':
            return location
        current = location['id']
        require(current in items and items[current]['container'],
                f'Invalid container {current}')


def descendants(items, container_id, *, include_archived=False):
    require(container_id in items and items[container_id]['container'], 'Expected a container')
    require(include_archived or items[container_id]['lifecycle'] == 'active', 'Container is archived')
    children = {}
    for key, row in items.items():
        if not include_archived and row['lifecycle'] != 'active':
            continue
        location = row['location']
        if location['kind'] == 'container':
            children.setdefault(location['id'], []).append(key)
    pending = children.get(container_id, []).copy()
    seen = {container_id}
    while pending:
        key = pending.pop()
        require(key not in seen, f'Containment cycle at {key}')
        seen.add(key)
        pending.extend(children.get(key, []))
    return sorted(seen - {container_id})


def borrowed_by(state, *person_ids):
    return sorted({row['item_id'] for row in state['loans']
                   if row['status'] == 'active' and set(person_ids).intersection(row['borrower_ids'])})


def current_movements(state):
    invalidated = {row['movement_id'] for row in state.get('corrections', [])
                   if 'movement_id' in row}
    return [row for row in state['movements'] if row['id'] not in invalidated]


def text_list(value):
    return isinstance(value, list) and all(isinstance(x, str) and x.strip() for x in value)


def timestamp(value):
    if isinstance(value, str) and value.endswith('Z'):
        value = value[:-1] + '+00:00'
    parsed = datetime.fromisoformat(value)
    require(parsed.utcoffset() is not None and 'T' in value, 'Expected timestamp with timezone')
    return parsed


def validate(state, people, places):
    items, locations, loans, tasks, events = (keyed(state[key]) for key in (*TABLES, 'movements'))

    def location(ref, *, current=False):
        kind = ref['kind']
        if kind == 'unknown':
            require(set(ref) == {'kind'}, 'Unknown location cannot have an ID')
        elif kind == 'container':
            key = ref['id']
            require(key in items and items[key]['container'], f'Invalid container {key}')
            if current:
                require(items[key]['lifecycle'] == 'active', f'Inactive container {key}')
        else:
            key = ref['id']
            require(key in locations and locations[key]['kind'] == kind, f'Invalid location {key}')

    def persons(ids):
        require(text_list(ids) and len(ids) == len(set(ids)), 'Invalid person IDs')
        for key in ids:
            require(key in people, f'Unknown person {key}')

    for row in locations.values():
        require(row['kind'] in KINDS, f"Invalid location kind for {row['id']}")
        if row['kind'] == 'place':
            require(row['id'] in places, f"Unknown shared place {row['id']}")

    for table in (items, locations):
        for row in table.values():
            require(isinstance(row['name'], str) and row['name'].strip()
                    and text_list(row['aliases']), f"Invalid name or aliases for {row['id']}")

    for key, row in items.items():
        require(row['lifecycle'] in LIFECYCLES and isinstance(row['container'], bool),
                f'Invalid lifecycle or capability for {key}')
        require(isinstance(row['category'], str) and row['category'].strip()
                and isinstance(row['description'], str), f'Invalid item details for {key}')
        owner = row['ownership']
        require(owner['kind'] in {'unknown', 'shared', 'people', 'third-party'}, f'Invalid ownership for {key}')
        if owner['kind'] == 'people':
            persons(owner['person_ids'])
            require(owner['person_ids'], f'Empty ownership for {key}')
        else:
            require('person_ids' not in owner, f'Unexpected owner IDs for {key}')
        if owner['kind'] == 'third-party':
            require(isinstance(owner.get('label'), str) and owner['label'].strip(),
                    f'Missing third-party owner label for {key}')
        require(isinstance(row.get('consumable', False), bool), f'Invalid consumable flag for {key}')
        if 'gift_from' in row:
            persons([row['gift_from']])
        quantities = row.get('quantities', [])
        require(isinstance(quantities, list), f'Invalid quantities for {key}')
        units = set()
        for quantity in quantities:
            amount, unit = quantity['value'], quantity['unit']
            require(type(amount) in (int, float) and math.isfinite(amount) and amount > 0
                    and isinstance(unit, str) and unit.strip() and unit not in units
                    and isinstance(quantity.get('approximate', False), bool),
                    f'Invalid quantity for {key}')
            units.add(unit)
        candidates = row.get('duplicate_candidates', [])
        require(text_list(candidates) and len(candidates) == len(set(candidates))
                and all(other in items and other != key for other in candidates),
                f'Invalid duplicate candidates for {key}')
        seen = {key}
        parent = row.get('split_from')
        while parent is not None:
            require(isinstance(parent, str) and parent in items and parent not in seen,
                    f'Invalid stock split for {key}')
            seen.add(parent)
            parent = items[parent].get('split_from')
        if row['last_confirmed'] is not None:
            date.fromisoformat(row['last_confirmed'])
        location(row['location'], current=True)
        require(row['lifecycle'] == 'active' or row['location'] == {'kind': 'unknown'},
                f'Inactive item has current location: {key}')
        effective_location(items, key)

    active = set()
    for key, row in loans.items():
        item_id = row['item_id']
        require(item_id in items and row['status'] in {'active', 'returned'}, f'Invalid loan {key}')
        persons(row['borrower_ids'])
        persons(row.get('lender_ids', []))
        unresolved = row.get('unresolved_borrowers', [])
        require(text_list(unresolved) and (row['borrower_ids'] or unresolved),
                f'Loan {key} must identify known or reported borrowers')
        dates = {field: date.fromisoformat(row[field]) for field in
                 ('started_on', 'due_on', 'returned_on') if field in row}
        for field in ('due_on', 'returned_on'):
            if field in dates and 'started_on' in dates:
                require(dates[field] >= dates['started_on'], f'Invalid loan dates for {key}')
        if row['status'] == 'active':
            require('returned_on' not in row and item_id not in active
                    and items[item_id]['lifecycle'] == 'active', f'Incompatible active loan {key}')
            active.add(item_id)

    open_returns = set()
    for key, row in tasks.items():
        item_id = row['item_id']
        require(item_id in items and row['status'] in {'pending', 'completed', 'canceled'},
                f'Invalid task {key}')
        direction = row.get('direction')
        require(direction is None or direction in DIRECTIONS, f'Invalid direction for {key}')
        if direction == 'return':
            loan_id = row['loan_id']
            loan = loans.get(loan_id)
            require(loan and loan['item_id'] == item_id, f'Invalid return loan for {key}')
            if row['status'] == 'pending':
                require(loan['status'] == 'active' and loan_id not in open_returns,
                        f'Incompatible pending return {key}')
                open_returns.add(loan_id)
            elif row['status'] == 'completed':
                require(loan['status'] == 'returned', f'Open loan for completed return {key}')
        else:
            require('loan_id' not in row, f'Unexpected loan reference for {key}')
        require(row['status'] != 'pending' or items[item_id]['lifecycle'] == 'active',
                f'Pending task for inactive item {key}')
        location(row['destination'], current=row['status'] == 'pending')
        require(row['status'] != 'completed' or direction in NON_TRANSFER_TASKS | {'return'}
                or row['destination']['kind'] != 'unknown', f'Missing completed destination for {key}')
        for field in ('created_at', 'closed_at'):
            if field in row:
                timestamp(row[field])
        if 'closed_on' in row:
            date.fromisoformat(row['closed_on'])
        require(not {'closed_at', 'closed_on'} <= row.keys(), f'Conflicting closure times for {key}')
        require(row['status'] != 'pending' or not {'closed_at', 'closed_on'}.intersection(row),
                f'Pending task has a closure time: {key}')

    completed = set()
    for key, row in events.items():
        item_id = row['item_id']
        require(item_id in items, f'Invalid movement item {key}')
        location(row['previous'])
        location(row['destination'])
        require(('confirmed_at' in row) != ('confirmed_on' in row),
                f'Expected one confirmation time for {key}')
        if 'confirmed_on' in row:
            date.fromisoformat(row['confirmed_on'])
            require(row.get('historical') is True and 'moved_at' not in row,
                    f'Day precision requires historical confirmation for {key}')
        else:
            confirmation = timestamp(row['confirmed_at'])
            if 'moved_at' in row:
                require(timestamp(row['moved_at']) <= confirmation, f'Invalid movement time for {key}')
        if 'task_id' in row:
            task_id = row['task_id']
            require(task_id in tasks and task_id not in completed, f'Invalid movement task {task_id}')
            task = tasks[task_id]
            require(task['item_id'] == item_id and task['destination'] == row['destination']
                    and task['status'] == 'completed' and task.get('direction') not in NON_TRANSFER_TASKS,
                    f'Movement disagrees with task {task_id}')
            completed.add(task_id)
    require(completed == {key for key, row in tasks.items() if row['status'] == 'completed'
                          and row.get('direction') not in NON_TRANSFER_TASKS},
            'Completed task missing movement')

    observations = keyed(state.get('observations', []))
    for key, row in observations.items():
        require(row['kind'] in {'observation', 'acquisition'} and
                isinstance(row['raw'], str) and row['raw'].strip(), f'Invalid observation {key}')
        timestamp(row['captured_at'])
        if row['kind'] == 'acquisition':
            require(row.get('acquired') is True, f'Unconfirmed acquisition {key}')
        candidates = row.get('candidate_item_ids', [])
        require(text_list(candidates) and len(candidates) == len(set(candidates))
                and all(id in items for id in candidates), f'Invalid observation candidates for {key}')
        status = row['status']
        require(status in {'pending', 'resolved', 'dismissed'}, f'Invalid observation status for {key}')
        if status == 'pending':
            require(not {'item_id', 'resolved_at'}.intersection(row), f'Pending observation closed: {key}')
        else:
            require(timestamp(row['resolved_at']) >= timestamp(row['captured_at']),
                    f'Observation resolved before capture: {key}')
            require((row.get('item_id') in items) if status == 'resolved' else 'item_id' not in row,
                    f'Invalid observation outcome for {key}')

    corrections = keyed(state.get('corrections', []))
    invalidated = set()
    for key, row in corrections.items():
        item_id = row['item_id']
        require(item_id in items, f'Invalid correction item for {key}')
        timestamp(row['confirmed_at'])
        fields = {'location', 'name'}.intersection(row)
        require(fields <= row['previous'].keys() and (fields or 'movement_id' in row),
                f'Invalid correction fields for {key}')
        if 'location' in fields:
            location(row['previous']['location'])
            location(row['location'])
        if 'name' in fields:
            require(text_list([row['previous']['name'], row['name']]), f'Invalid corrected name for {key}')
        if 'movement_id' in row:
            movement_id = row['movement_id']
            require(movement_id in events and events[movement_id]['item_id'] == item_id
                    and movement_id not in invalidated, f'Invalid correction movement for {key}')
            invalidated.add(movement_id)

    for table in (items, loans, tasks, events, observations, corrections):
        for key, row in table.items():
            require(text_list(row['provenance']) and row['provenance'], f'Missing provenance for {key}')


_ITEM_EXAMPLE = dict(id='heater-box', name='Heater box', aliases=[], category='packaging',
                     description='Box for the electric panel heater', container=True, lifecycle='active',
                     ownership={'kind': 'unknown'}, location={'kind': 'place', 'id': 'home'},
                     last_confirmed='2026-12-11')
# The operations transition accepts, with their arguments. transition rejects missing and unexpected
# arguments against these forms, so the forms an agent is shown cannot drift from what the rules do.
OPERATIONS = {
    'capture': {
        'required': ['observation', 'provenance'],
        'optional': [],
        'notes': ("Record what the user reported about an item as a pending observation, without deciding yet "
                  "whether it is a new item or an existing one. Use this whenever no other operation fits or you "
                  "are unsure which item it is. observation: id, kind ('observation', or 'acquisition' with "
                  "acquired: true for something newly bought or received), raw (the user's own words), "
                  "captured_at (timestamp with timezone), and optionally candidate_item_ids. Resolve it later "
                  "with reconcile or dismiss."),
        'example': {'observation': {'id': 'obs-heater-box', 'kind': 'observation',
                                    'raw': 'The heater box is at home and needs to go back to storage',
                                    'captured_at': '2026-12-11T15:00:00-08:00', 'candidate_item_ids': []},
                    'provenance': ['User said it in chat']},
    },
    'reconcile': {
        'required': ['observation_id', 'confirmed_at', 'provenance'],
        'optional': ['item_id', 'item', 'confirmed_new', 'confirmed_distinct'],
        'notes': ("Resolve a pending observation: give item_id to link it to an existing item, or item (with "
                  "confirmed_new, as for add) to create the item it describes. Exactly one of item_id or item."),
        'example': {'observation_id': 'obs-heater-box', 'item_id': 'heater-box',
                    'confirmed_at': '2026-12-11T15:05:00-08:00', 'provenance': ['User confirmed which item']},
    },
    'dismiss': {
        'required': ['observation_id', 'confirmed_at', 'provenance'],
        'optional': [],
        'notes': "Close a pending observation that turned out not to need an inventory change.",
        'example': {'observation_id': 'obs-heater-box', 'confirmed_at': '2026-12-11T15:05:00-08:00',
                    'provenance': ['User said to drop it']},
    },
    'add': {
        'required': ['item', 'confirmed_new', 'provenance'],
        'optional': ['confirmed_distinct'],
        'notes': ("Add an item the user clearly described as new. item: id (lowercase letters, digits and "
                  "hyphens), name, aliases, category, description, container (can hold other items), lifecycle "
                  "'active', ownership ({'kind': 'unknown'} unless the user said), location (a known location "
                  "or container, or {'kind': 'unknown'}) and last_confirmed (a date or null). Optional: "
                  "consumable, quantities, gift_from. Set confirmed_new only after the user confirms it is new. "
                  "If the preview reports similar items, set confirmed_distinct only after the user says it is a "
                  "different one. When unsure, use capture instead."),
        'example': {'item': _ITEM_EXAMPLE, 'confirmed_new': True, 'provenance': ['User described a new item']},
    },
    'move': {
        'required': ['item_id', 'provenance', 'confirmed_at', 'destination', 'event_id'],
        'optional': ['moved_at'],
        'notes': "Record that an item moved. destination is a known location or container.",
        'example': {'item_id': 'cup', 'event_id': 'move-cup', 'destination': {'kind': 'storage', 'id': 'shelf-b'},
                    'provenance': ['User confirmed transfer'], 'confirmed_at': '2026-11-29T12:00:00Z'},
    },
    'correct': {
        'required': ['item_id', 'provenance', 'confirmed_at', 'correction_id'],
        'optional': ['destination', 'name', 'movement_id'],
        'notes': ("Fix an item's current placement or name, or invalidate a recorded movement (movement_id). "
                  "The original record is kept."),
        'example': {'item_id': 'cup', 'correction_id': 'correct-cup', 'movement_id': 'move-cup',
                    'destination': {'kind': 'unknown'}, 'provenance': ['User invalidated reported move'],
                    'confirmed_at': '2026-11-29T13:00:00Z'},
    },
    'dispose': {
        'required': ['item_id', 'lifecycle', 'confirmed_at', 'provenance'],
        'optional': [],
        'notes': "Retire an item: lifecycle is discarded, donated, sold or retired. Its history is kept.",
        'example': {'item_id': 'cup', 'lifecycle': 'donated', 'confirmed_at': '2026-11-29T13:00:00Z',
                    'provenance': ['User said they donated it']},
    },
    'plan': {
        'required': ['task', 'provenance'],
        'optional': [],
        'notes': ("Plan an item's pending transfer or check. task: id, item_id, destination, and optionally "
                  "direction (pickup, drop-off, relocate, locate, process, or return with loan_id) and "
                  "created_at. Inventory tasks do not appear in list_tasks; for a personal reminder, also use "
                  "capture_task."),
        'example': {'task': {'id': 'task-heater-box-storage', 'item_id': 'heater-box', 'direction': 'relocate',
                             'destination': {'kind': 'storage', 'id': 'storage-unit'}},
                    'provenance': ['User asked to return the box to storage']},
    },
    'complete': {
        'required': ['task_id', 'confirmed_at', 'provenance'],
        'optional': ['destination', 'event_id', 'moved_at', 'returned_on'],
        'notes': ("Complete an inventory task. A transfer also moves the item and needs event_id; destination "
                  "overrides the planned one."),
        'example': {'task_id': 'task-heater-box-storage', 'event_id': 'move-heater-box',
                    'confirmed_at': '2026-12-12T10:00:00-08:00', 'provenance': ['User said it is in storage']},
    },
    'cancel': {
        'required': ['task_id', 'confirmed_at', 'provenance'],
        'optional': [],
        'notes': "Cancel an inventory task that is no longer needed.",
        'example': {'task_id': 'task-heater-box-storage', 'confirmed_at': '2026-12-12T10:00:00-08:00',
                    'provenance': ['User changed plans']},
    },
    'lend': {
        'required': ['loan', 'provenance'],
        'optional': ['destination', 'event_id', 'confirmed_at'],
        'notes': ("Record a loan. loan: id, item_id, borrower_ids (verified person IDs; may be empty when "
                  "unresolved_borrowers names them), and optionally unresolved_borrowers, lender_ids, started_on "
                  "and due_on. With destination, the item moves too, which needs event_id and confirmed_at."),
        'example': {'loan': {'id': 'loan-cup', 'item_id': 'cup', 'borrower_ids': [],
                             'unresolved_borrowers': ['a neighbour'], 'started_on': '2026-11-29'},
                    'provenance': ['User lent it']},
    },
    'return': {
        'required': ['loan_id', 'destination', 'event_id', 'confirmed_at', 'provenance'],
        'optional': ['returned_on', 'moved_at'],
        'notes': "Close a loan and move the item to where it came back to.",
        'example': {'loan_id': 'loan-cup', 'destination': {'kind': 'storage', 'id': 'shelf-a'},
                    'event_id': 'move-cup-back', 'confirmed_at': '2026-12-01T09:00:00Z',
                    'provenance': ['User got it back']},
    },
}


def check_form(operation, data):
    """Reject an operation or arguments that its form does not list."""
    require(operation in OPERATIONS, f'Unknown operation {operation}. Operations: {", ".join(OPERATIONS)}')
    form = OPERATIONS[operation]
    missing = sorted(set(form['required']) - data.keys())
    unexpected = sorted(data.keys() - set(form['required']) - set(form['optional']))
    require(not missing and not unexpected,
            f'{operation}: missing {missing or "nothing"}, unexpected {unexpected or "nothing"}')


def transition(state, people, places, operation, **data):
    """Plan a single confirmed mutation. Persist the result as one Git commit."""
    check_form(operation, data)
    validate(state, people, places)
    result = deepcopy(state)
    items, loans, tasks = (keyed(result[key]) for key in ('items', 'loans', 'tasks'))
    at = data.get('confirmed_at')
    source = deepcopy(data['provenance'])
    require(text_list(source) and source, 'Mutation requires provenance')

    def move(item_id, destination, task_id=None, *, record=True):
        destination = deepcopy(destination)
        require(item_id in items, f'Unknown item {item_id}')
        item = items[item_id]
        require(item['lifecycle'] == 'active', f'Inactive item {item_id}')
        require(isinstance(at, str), 'Moving an item needs confirmed_at')
        require(not record or 'event_id' in data, 'Moving an item needs event_id for its movement record')
        if record:
            event = dict(id=data['event_id'], item_id=item_id, previous=item['location'],
                         destination=destination, confirmed_at=at, provenance=source)
            if task_id is not None:
                event['task_id'] = task_id
            if 'moved_at' in data:
                event['moved_at'] = data['moved_at']
            result['movements'].append(event)
        item['location'] = destination
        item['last_confirmed'] = timestamp(at).date().isoformat()
        item['provenance'] = [*item['provenance'], *source]
        item.pop('uncertainty', None)

    def close_loan(loan_id):
        loan = loans[loan_id]
        require(loan['status'] == 'active', 'Loan is already closed')
        loan['status'] = 'returned'
        if 'returned_on' in data:
            loan['returned_on'] = data['returned_on']
        loan['provenance'] = [*loan['provenance'], *source]

    def add_item(provenance, candidates=()):
        item = deepcopy(data['item'])
        require(isinstance(item, dict) and isinstance(item.get('name'), str) and text_list(item.get('aliases')),
                'item needs a name and a list of aliases')
        matches = set(candidates)
        for name in (item['name'], *item['aliases']):
            matches.update(resolve(items, name, include_archived=True))
        require(data.get('confirmed_new') is True, f'Confirm new item first. Matches: {sorted(matches)}')
        require(not matches or data.get('confirmed_distinct') is True,
                f'Review duplicate candidates: {sorted(matches)}')
        item['provenance'] = provenance
        result['items'].append(item)
        return item['id']

    if operation == 'add':
        add_item(source)
    elif operation == 'capture':
        observation = deepcopy(data['observation'])
        require(isinstance(observation, dict), 'observation must be a record')
        observation.update(status='pending', provenance=source)
        result.setdefault('observations', []).append(observation)
    elif operation in {'reconcile', 'dismiss'}:
        observations = keyed(result.get('observations', []))
        require(data['observation_id'] in observations, f"Unknown observation {data['observation_id']}")
        observation = observations[data['observation_id']]
        require(observation['status'] == 'pending', 'Observation is already closed')
        observation['provenance'] = [*observation['provenance'], *source]
        observation['resolved_at'] = at
        if operation == 'dismiss':
            observation['status'] = 'dismissed'
        else:
            require(('item' in data) != ('item_id' in data), 'Select an existing item or propose a new one')
            observation['status'] = 'resolved'
            observation['item_id'] = (add_item(observation['provenance'],
                                                observation.get('candidate_item_ids', []))
                                      if 'item' in data else data['item_id'])
    elif operation == 'plan':
        task = deepcopy(data['task'])
        task.update(status='pending', provenance=source)
        result['tasks'].append(task)
    elif operation in {'complete', 'cancel'}:
        require(data['task_id'] in tasks, f"Unknown task {data['task_id']}")
        task = tasks[data['task_id']]
        require(task['status'] == 'pending', 'Task is already closed')
        if operation == 'complete':
            direction = task.get('direction')
            if direction not in NON_TRANSFER_TASKS:
                task['destination'] = deepcopy(data.get('destination', task['destination']))
                require(direction == 'return' or task['destination']['kind'] != 'unknown',
                        'Completion requires a confirmed destination')
                move(task['item_id'], task['destination'], task['id'])
            if direction == 'return':
                close_loan(task['loan_id'])
        task['status'] = 'completed' if operation == 'complete' else 'canceled'
        timestamp(at)
        task['closed_at'] = at
        task['provenance'] = [*task['provenance'], *source]
    elif operation == 'lend':
        loan = deepcopy(data['loan'])
        loan.update(status='active', provenance=source)
        result['loans'].append(loan)
        if 'destination' in data:
            move(loan['item_id'], data['destination'])
    elif operation == 'return':
        loan_id = data['loan_id']
        require(loan_id in loans, f'Unknown loan {loan_id}')
        loan = loans[loan_id]
        task = next((task for task in tasks.values() if task.get('loan_id') == loan_id
                     and task['status'] == 'pending'), None)
        if task:
            task.update(status='completed', destination=deepcopy(data['destination']), closed_at=at,
                        provenance=[*task['provenance'], *source])
        move(loan['item_id'], data['destination'], task['id'] if task else None)
        close_loan(loan_id)
    elif operation == 'move':
        move(data['item_id'], data['destination'])
    elif operation == 'correct':
        item_id = data['item_id']
        require(item_id in items, f'Unknown item {item_id}')
        item = items[item_id]
        correction = dict(id=data['correction_id'], item_id=item_id, previous={},
                          confirmed_at=at, provenance=source)
        if 'movement_id' in data:
            movement_id = data['movement_id']
            effective = [row for row in current_movements(result) if row['item_id'] == item_id]
            require(any(row['id'] == movement_id for row in effective),
                    'Expected a current movement for this item')
            latest = effective[-1]['id'] == movement_id
            if latest and item['lifecycle'] == 'active':
                require('destination' in data, 'Supply corrected placement or explicit unknown')
            elif not latest:
                require('destination' not in data,
                        'Correct current placement separately from a historical movement')
            correction['movement_id'] = movement_id
        if 'destination' in data:
            correction['previous']['location'] = item['location']
            move(item_id, data['destination'], record=False)
            correction['location'] = item['location']
        if 'name' in data:
            correction['previous']['name'] = item['name']
            correction['name'] = data['name']
            item['aliases'] = list(dict.fromkeys([*item['aliases'], item['name']]))
            item['name'] = data['name']
            if 'destination' not in data:
                item['provenance'] = [*item['provenance'], *source]
        result.setdefault('corrections', []).append(correction)
    elif operation == 'dispose':
        item_id = data['item_id']
        require(item_id in items, f'Unknown item {item_id}')
        require(data['lifecycle'] in LIFECYCLES - {'active'}, 'Invalid disposal lifecycle')
        # Disposal alone confirms lifecycle, without asserting a physical transfer.
        move(item_id, {'kind': 'unknown'}, record=False)
        items[item_id]['lifecycle'] = data['lifecycle']
    else:
        raise ValueError(f'Unknown operation {operation}')
    validate(result, people, places)
    return result


def main():
    folder = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['validate', 'find', 'person', 'where', 'descendants',
                                            'borrowed-by', 'pending', 'observations', 'movements', 'transition'])
    parser.add_argument('value', nargs='?')
    parser.add_argument('--history', action='store_true', help='Include archived records')
    args = parser.parse_args()
    if args.command not in {'validate', 'pending', 'observations', 'movements'} and args.value is None:
        parser.error(f'{args.command} requires an argument')
    try:
        state = load(folder)
        items = keyed(state['items'])
        people = people_records(folder.parent)
        places = {p.stem for p in (folder.parent / 'places').glob('*.json')
                  if read_json(p).get('id') == p.stem}
        validate(state, people, places)
        if args.command == 'transition':
            request = read_json(Path(args.value))
            output = transition(state, people, places, request.pop('operation'), **request)
        elif args.command == 'find':
            output = resolve(items, args.value, include_archived=args.history)
        elif args.command == 'person':
            output = resolve(people, args.value)
        elif args.command == 'where':
            require(args.history or items[args.value]['lifecycle'] == 'active', 'Item is archived')
            output = effective_location(items, args.value)
        elif args.command == 'descendants':
            output = descendants(items, args.value, include_archived=args.history)
        elif args.command == 'borrowed-by':
            matches = resolve(people, args.value)
            require(len(matches) == 1, f'Expected one borrower match: {matches}')
            output = borrowed_by(state, *matches)
        elif args.command == 'pending':
            output = sorted((r for r in state['tasks'] if (args.history or r['status'] == 'pending')
                             and (not args.value or r.get('run_id') == args.value)),
                            key=lambda r: r['id'])
        elif args.command == 'observations':
            output = sorted((r for r in state.get('observations', [])
                             if args.history or r['status'] == 'pending'), key=lambda r: r['id'])
        elif args.command == 'movements':
            output = ({'movements': state['movements'], 'corrections': state.get('corrections', [])}
                      if args.history else current_movements(state))
        else:
            output = 'Valid inventory'
        print(json.dumps(output, indent=2, ensure_ascii=False))
    except (ValueError, KeyError, TypeError, OSError) as error:
        parser.exit(1, f'{error}\n')


if __name__ == '__main__':
    main()
