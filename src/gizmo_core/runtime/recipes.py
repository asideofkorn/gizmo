"""Validate, query, and propose changes to workspace Recipes records."""
import argparse
from copy import deepcopy
from datetime import date, datetime
from fractions import Fraction
import hashlib
import json
import math
from pathlib import Path
import re
import sys
import unicodedata
from urllib.parse import urlsplit


TABLES = ('ingredients', 'recipes', 'cooking-instances', 'feedback')
LIFECYCLES = {'active', 'archived'}
INTERPRETATIONS = {'imported', 'interpreted', 'confirmed', 'ambiguous'}
UNITS = frozenset(
    'mg g kg oz lb mL L tsp tbsp cup fl-oz pt qt gal count each clove stalk sprig head '
    'leaf slice piece pinch dash package can jar bottle bunch serving batch loaf stick mm cm m'.split()
)
EXACT_GROUPS = ({'mg': 1, 'g': 1000, 'kg': 1000000}, {'mL': 1, 'L': 1000})


def require(condition, message):
    if not condition:
        raise ValueError(message)


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8'))


def load(folder):
    """Read all four v1 tables. Missing files mean the snapshot is inactive."""
    folder = Path(folder)
    state = {}
    for table in TABLES:
        path = folder / f'{table}.json'
        require(path.is_file(), f'Recipes is not active: missing {path.name}')
        doc = read_json(path)
        require(isinstance(doc, dict) and type(doc.get('schema_version')) is int
                and doc['schema_version'] == 1 and isinstance(doc.get('records'), list),
                f'{path.name}: expected a v1 records table')
        state[table] = doc['records']
    return state


def digest(state):
    """Identify a proposal base across all four tables."""
    content = json.dumps(state, sort_keys=True, ensure_ascii=True, allow_nan=False,
                         separators=(',', ':')).encode()
    return hashlib.sha256(content).hexdigest()


def text(value):
    return isinstance(value, str) and bool(value.strip())


def slug(value):
    return isinstance(value, str) and re.fullmatch(r'[a-z0-9][a-z0-9-]*', value) is not None


def sequence(value, label):
    require(isinstance(value, list), f'{label}: expected an array')
    return value


def text_list(value, label, *, nonempty=False):
    require(isinstance(value, list) and (value or not nonempty) and all(map(text, value)),
            f'{label}: expected text entries')


def keyed(rows, label):
    result = {}
    for row in sequence(rows, label):
        require(isinstance(row, dict) and slug(row.get('id')), f'{label}: invalid ID')
        key = row['id']
        require(key not in result, f'{label}: duplicate ID {key}')
        result[key] = row
    return result


def day(value):
    require(isinstance(value, str) and re.fullmatch(r'\d{4}-\d{2}-\d{2}', value),
            'Expected an ISO date')
    return date.fromisoformat(value)


def timestamp(value):
    require(text(value), 'Expected an ISO timestamp')
    parsed = datetime.fromisoformat(value[:-1] + '+00:00' if value.endswith('Z') else value)
    require(parsed.utcoffset() is not None, 'Timestamp requires a timezone')
    return parsed


def provenance(row):
    text_list(row.get('provenance'), 'Provenance', nonempty=True)


def validate_archive(row):
    if row['lifecycle'] == 'archived':
        archived_at = timestamp(row.get('archived_at'))
        text_list(row.get('archive_provenance'), 'Archive provenance', nonempty=True)
        if row.get('kind') == 'recipe':
            require(archived_at >= timestamp(row['revisions'][-1]['created_at']),
                    'Recipe archived before its current revision')
    else:
        require(not {'archived_at', 'archive_provenance'} & row.keys(), 'Active record has archive details')


def normalize(value):
    composed = unicodedata.normalize('NFKD', value.casefold())
    return ' '.join(re.findall(r'[^\W_]+', ''.join(
        char for char in composed if not unicodedata.combining(char))))


def find(state, table, query, *, include_archived=False):
    """Return all equally ranked recipe or ingredient records with a name match."""
    require(table in {'recipes', 'ingredients'}, 'Only recipes and ingredients have names')
    query = normalize(query)
    if not query:
        return []
    hits = []
    for row in state[table]:
        if row.get('kind') == 'draft' or (row['lifecycle'] != 'active' and not include_archived):
            continue
        name = row['revisions'][-1]['name'] if table == 'recipes' else row['name']
        names = [normalize(value) for value in [name, *row['aliases']]]
        if query == normalize(row['id']):
            hits.append((0, row['id'], row))
        elif query in names:
            hits.append((1, row['id'], row))
        elif any(set(query.split()) <= set(value.split()) for value in names):
            hits.append((2, row['id'], row))
    best = min((rank for rank, _, _ in hits), default=None)
    return [deepcopy(row) for rank, _, row in sorted(hits) if rank == best]


def checked_ref(ref, kind, *, revision=False):
    keys = {'kind', 'id', 'revision_id'} if revision else {'kind', 'id'}
    require(isinstance(ref, dict) and ref.keys() == keys and ref['kind'] == kind
            and slug(ref['id']) and (not revision or slug(ref['revision_id'])),
            f'Expected a verified {kind} reference')
    return ref['id']


def revision_from(recipes, ref, *, include_archived=True):
    recipe_id = checked_ref(ref, 'recipe-revision', revision=True)
    recipe = recipes.get(recipe_id)
    require(recipe and recipe.get('kind') == 'recipe', f'Unknown recipe {recipe_id}')
    require(include_archived or recipe['lifecycle'] == 'active', f'Recipe is archived: {recipe_id}')
    revision = next((row for row in recipe['revisions'] if row['id'] == ref['revision_id']), None)
    require(revision is not None, f'Unknown recipe revision {recipe_id}/{ref["revision_id"]}')
    return revision


def resolve_revision(state, ref, *, include_archived=True):
    """Resolve only the pinned revision, including archived history by default."""
    return deepcopy(revision_from(keyed(state['recipes'], 'Recipes'), ref,
                                  include_archived=include_archived))


def ingredient_from(ingredients, ref, *, include_archived=True):
    ingredient_id = checked_ref(ref, 'ingredient')
    ingredient = ingredients.get(ingredient_id)
    require(ingredient is not None, f'Unknown ingredient {ingredient_id}')
    require(include_archived or ingredient['lifecycle'] == 'active',
            f'Ingredient is archived: {ingredient_id}')
    return ingredient


def resolve_ingredient(state, ref, *, include_archived=True):
    return deepcopy(ingredient_from(keyed(state['ingredients'], 'Ingredients'), ref,
                                    include_archived=include_archived))


def unresolved_ref(ref, kind, candidates):
    require(isinstance(ref, dict) and ref.keys() == {'kind', 'label', 'candidate_ids'}
            and ref['kind'] == f'unresolved-{kind}' and text(ref['label']),
            f'Expected an unresolved {kind} reference with original label')
    ids = sequence(ref['candidate_ids'], 'Unresolved candidates')
    require(all(slug(key) and key in candidates for key in ids) and len(ids) == len(set(ids)),
            f'Invalid {kind} candidates')


def exact_factor(from_unit, to_unit):
    """Return a defined unit-only conversion. Form and portion are separate."""
    require(isinstance(from_unit, str) and isinstance(to_unit, str)
            and from_unit in UNITS and to_unit in UNITS, 'Unknown unit')
    if from_unit == to_unit:
        return Fraction(1)
    for group in EXACT_GROUPS:
        if from_unit in group and to_unit in group:
            return Fraction(group[from_unit], group[to_unit])
    raise ValueError(f'No exact conversion from {from_unit} to {to_unit}')


def amount(value):
    if isinstance(value, str) and re.fullmatch(r'[1-9][0-9]*/[1-9][0-9]*', value):
        return Fraction(value)
    require((type(value) is int or type(value) is float and math.isfinite(value)) and value > 0,
            'Quantity requires a positive finite number or fraction')
    return Fraction(str(value))


def quantity(row):
    require(isinstance(row, dict), 'Expected a quantity object')
    kind = row.get('kind')
    if kind == 'qualitative':
        require(row.keys() == {'kind', 'text'} and text(row['text']), 'Invalid qualitative quantity')
        return
    require(isinstance(row.get('unit'), str) and row['unit'] in UNITS, 'Invalid quantity unit')
    if kind in {'exact', 'approximate'}:
        require(row.keys() == {'kind', 'value', 'unit'}, f'Invalid {kind} quantity')
        amount(row['value'])
    elif kind == 'range':
        require(row.keys() == {'kind', 'minimum', 'maximum', 'unit'}, 'Invalid range quantity')
        require(amount(row['minimum']) <= amount(row['maximum']), 'Reversed quantity range')
    else:
        raise ValueError(f'Unknown quantity kind {kind}')


def measurement_state(row):
    require(isinstance(row, dict) and row.keys() == {'form', 'portion'}
            and all(value is None or slug(value) for value in row.values()),
            'Measurement state requires form and portion slugs or explicit nulls')


def validate_substitution(row, ingredients):
    ingredient_from(ingredients, row['ingredient_ref'])
    require(text(row.get('context')), 'Substitution requires a culinary context')
    text_list(row.get('constraints'), 'Substitution constraints')
    if 'ratio' in row:
        ratio = row['ratio']
        require(ratio.get('kind') in {'exact', 'estimate'} and text(ratio.get('basis')),
                'Substitution ratio requires a kind and a basis')
        allowed = {'exact'} if ratio['kind'] == 'exact' else {'exact', 'range', 'approximate'}
        for field in ('original_quantity', 'substitute_quantity'):
            quantity(ratio[field])
            require(ratio[field]['kind'] in allowed, 'Substitution ratio requires numeric quantities')
        provenance(ratio)


def validate_requirement(row, ingredients):
    ref = row['ingredient_ref']
    identity_unresolved = ref.get('kind') == 'unresolved-ingredient'
    if identity_unresolved:
        unresolved_ref(ref, 'ingredient', ingredients)
    else:
        ingredient_from(ingredients, ref)
    quantity(row['quantity'])
    measurement_state(row['measurement_state'])
    require(type(row.get('optional')) is bool and text(row.get('original_text'))
            and row.get('interpretation') in INTERPRETATIONS, 'Invalid requirement metadata')
    ambiguous = row['interpretation'] == 'ambiguous'
    require(not identity_unresolved or ambiguous, 'Unresolved ingredient requires ambiguous interpretation')
    measures = 0
    last_result = None
    for step in sequence(row.get('operations'), 'Preparation operations'):
        if step.get('kind') == 'measure':
            require(step.keys() == {'kind'}, 'Measure declares one position in the sequence')
            require(last_result is None or last_result == row['measurement_state'],
                    'Preparation result disagrees with measurement state')
            measures += 1
        else:
            require(step.get('kind') == 'prep' and text(step.get('action'))
                    and set(step) <= {'kind', 'action', 'result'}, 'Invalid preparation operation')
            last_result = step.get('result')
            if 'result' in step:
                measurement_state(last_result)
    require(measures <= 1, 'A requirement can only be measured once')
    if not ambiguous and row['quantity']['kind'] != 'qualitative':
        require(measures == 1, 'A numeric requirement needs an explicit measure operation')
    for substitution in sequence(row.get('substitutions'), 'Substitutions'):
        validate_substitution(substitution, ingredients)


def validate_instructions(rows, requirements):
    allocations = {}
    require(sequence(rows, 'Recipe instructions'), 'Recipe revision needs instructions')
    for row in rows:
        require(text(row.get('text')), 'Instruction requires text')
        seen = set()
        for use in sequence(row.get('uses'), 'Instruction uses'):
            key = use.get('requirement_id')
            require(key in requirements and key not in seen and set(use) <= {'requirement_id', 'quantity'},
                    f'Invalid instruction requirement use {key}')
            seen.add(key)
            if 'quantity' not in use:
                continue
            allocated, required = use['quantity'], requirements[key]['quantity']
            quantity(allocated)
            if 'unit' not in allocated or 'unit' not in required:
                continue
            factor = exact_factor(allocated['unit'], required['unit'])
            if allocated['kind'] == required['kind'] == 'exact':
                value = amount(allocated['value']) * factor
                allocations[key] = allocations.get(key, Fraction()) + value
                require(allocations[key] <= amount(required['value']),
                        f'Instruction allocations exceed requirement {key}')


def validate_source(source):
    require(source.get('kind') in {'import', 'voice', 'authored'} and text(source.get('original_text')),
            'Recipe source requires kind and original text')
    # captured_on is required; null records an unknown date (an undated input), never an omission.
    require('captured_on' in source, 'Recipe source requires captured_on (null when the date is unknown)')
    if source['captured_on'] is not None:
        day(source['captured_on'])
    if source['kind'] == 'import' or 'url' in source:
        require(text(source.get('url')), 'Imported source requires its URL')
        url = urlsplit(source['url'])
        require(url.scheme in {'https', 'http'} and url.hostname, 'Invalid source URL')
    if source['kind'] == 'import' or 'attribution' in source:
        require('attribution' in source and (source['attribution'] is None or text(source['attribution'])),
                'Supply source attribution or explicit null')


def validate_revision(revision, ingredients):
    require(text(revision.get('name')), 'Recipe revision requires a name')
    timestamp(revision.get('created_at'))
    provenance(revision)
    validate_source(revision['source'])
    quantity(revision['yield'])
    requirements = keyed(revision['requirements'], 'Requirements')
    for row in requirements.values():
        validate_requirement(row, ingredients)
    validate_instructions(revision['instructions'], requirements)



def validate_family(recipe, recipes, instances):
    key = recipe['id']
    first = recipe['revisions'][0]
    parent_ref = first.get('parent_ref')
    family_id = recipe.get('family_id')
    require(slug(family_id), f'Invalid family ID for {key}')
    if parent_ref is None:
        require(family_id == key and not {'parent_ref', 'rationale', 'cooking_ref'} & first.keys(),
                f'Invalid original recipe lineage for {key}')
        return
    seen = {key}
    current = recipe
    while parent_ref is not None:
        parent_revision = revision_from(recipes, parent_ref)
        parent_id = parent_ref['id']
        require(parent_id not in seen, f'Cyclic recipe lineage at {parent_id}')
        seen.add(parent_id)
        require(recipes[parent_id].get('family_id') == family_id
                and timestamp(parent_revision['created_at']) <= timestamp(current['revisions'][0]['created_at']),
                f'Invalid parent family or chronology for {current["id"]}')
        current = recipes[parent_id]
        parent_ref = current['revisions'][0].get('parent_ref')
    require(current['id'] == family_id, f'Invalid family root for {key}')
    require(text(first.get('rationale')), f'Variant {key} requires a rationale')
    if 'cooking_ref' in first:
        cooking_id = checked_ref(first['cooking_ref'], 'cooking-instance')
        instance = instances.get(cooking_id)
        require(instance is not None and instance['recipe_ref'] == first['parent_ref'],
                'Promoted variant must pin the cooking instance recipe revision')


def person_ref(ref, person_ids, *, allow_unresolved=False):
    if allow_unresolved and isinstance(ref, dict) and ref.get('kind') == 'unresolved-person':
        unresolved_ref(ref, 'person', person_ids)
        return
    key = checked_ref(ref, 'person')
    require(key in person_ids, f'Unverified person {key}')


def validate_instance(row, recipes, ingredients, person_ids):
    revision = revision_from(recipes, row['recipe_ref'])
    requirements = keyed(revision['requirements'], 'Requirements')
    day(row.get('cooked_on'))
    provenance(row)
    for field in ('planned_yield', 'actual_yield'):
        require(field in row, f'Cooking needs {field} or explicit null')
        if row[field] is not None:
            quantity(row[field])
    if 'notes' in row:
        require(text(row['notes']), 'Cooking notes require text')
    for ref in sequence(row.get('participants'), 'Cooking participants'):
        person_ref(ref, person_ids, allow_unresolved=True)
    for use in sequence(row.get('actual_uses'), 'Actual uses'):
        key = use.get('requirement_id')
        require(key is None or key in requirements, f'Unknown cooking requirement {key}')
        require('ingredient_ref' in use or key is not None, 'Identify actual ingredient or requirement')
        if 'ingredient_ref' in use:
            ref = use['ingredient_ref']
            if ref.get('kind') == 'unresolved-ingredient':
                unresolved_ref(ref, 'ingredient', ingredients)
            else:
                ingredient_from(ingredients, ref)
        if 'quantity' in use and use['quantity'] is not None:
            quantity(use['quantity'])
        if 'measurement_state' in use:
            measurement_state(use['measurement_state'])
        require(text(use.get('reported_text')), 'Actual use requires reported evidence')
    text_list(row.get('deviations'), 'Reported deviations')


def validate_feedback(row, recipes, instances, person_ids):
    provenance(row)
    day(row.get('reported_on'))
    require(row.get('status') in {'draft', 'recorded'} and text(row.get('original_text'))
            and row.get('basis') in {'reported', 'inferred'} and 'uncertainty' in row
            and (row['uncertainty'] is None or text(row['uncertainty'])),
            'Feedback needs status, original text, basis and uncertainty or explicit null')
    draft = row['status'] == 'draft'
    if row.get('person_ref') is not None or not draft:
        person_ref(row.get('person_ref'), person_ids, allow_unresolved=draft)
    if row.get('recipe_ref') is not None or not draft:
        revision_from(recipes, row.get('recipe_ref'))
    if 'cooking_ref' in row:
        key = checked_ref(row['cooking_ref'], 'cooking-instance')
        require(key in instances and row.get('recipe_ref') == instances[key]['recipe_ref'],
                'Feedback target must pin the cooking instance recipe revision')


def validate_feedback_resolution(row, feedback):
    if 'resolution_ref' not in row:
        require('resolved_at' not in row, 'Feedback closure requires a resolution')
        return
    key = checked_ref(row['resolution_ref'], 'feedback')
    resolved = feedback.get(key)
    require(row['status'] == 'draft' and resolved and resolved['status'] == 'recorded',
            'Feedback resolution requires a recorded target')
    require(all(row[field] == resolved[field] for field in ('reported_on', 'original_text', 'basis')),
            'Keep what was originally reported when reconciling identity')
    require(timestamp(row.get('resolved_at')).date() >= day(row['reported_on']),
            'Feedback resolved before it was reported')


def validate_draft(row, recipes, ingredients, instances, feedback, person_ids):
    provenance(row)
    timestamp(row.get('captured_at'))
    require(row.get('intent') in {'recipe', 'variant', 'cooking', 'feedback'}
            and row.get('status') in {'pending', 'resolved', 'dismissed'} and text(row.get('raw')),
            'Invalid capture draft')

    def validate_target(ref):
        kind = ref.get('kind')
        if kind == 'recipe-revision':
            revision_from(recipes, ref)
        elif kind == 'ingredient':
            ingredient_from(ingredients, ref)
        elif kind == 'person':
            person_ref(ref, person_ids)
        else:
            tables = {'cooking-instance': instances, 'feedback': feedback}
            require(kind in tables and checked_ref(ref, kind) in tables[kind], 'Unknown draft target')

    candidates = sequence(row.get('candidates'), 'Draft candidates')
    for ref in candidates:
        validate_target(ref)
    require(all(ref not in candidates[:index] for index, ref in enumerate(candidates)),
            'Duplicate draft candidates')
    if row['status'] == 'pending':
        require(not {'resolved_at', 'resolution_ref'} & row.keys(), 'Pending draft has a closure')
        return
    require(timestamp(row.get('resolved_at')) >= timestamp(row['captured_at']),
            'Draft closed before it was captured')
    if row['status'] == 'resolved':
        intent_kinds = {'recipe': 'recipe-revision', 'variant': 'recipe-revision',
                        'cooking': 'cooking-instance', 'feedback': 'feedback'}
        target = row['resolution_ref']
        require(target.get('kind') == intent_kinds[row['intent']], 'Draft resolution has the wrong kind')
        validate_target(target)
        if row['intent'] in {'recipe', 'variant'}:
            revision = revision_from(recipes, target)
            require(('parent_ref' in revision) == (row['intent'] == 'variant'),
                    'Draft resolution disagrees with recipe lineage')
        elif row['intent'] == 'feedback':
            require(feedback[target['id']]['status'] == 'recorded',
                    'Feedback resolution requires a recorded target')
    else:
        require('resolution_ref' not in row, 'Dismissed draft has a resolution')


def validate(state, person_ids=()):
    """Validate one coherent snapshot and its verified People IDs."""
    require(isinstance(state, dict) and state.keys() == set(TABLES), 'Invalid Recipes tables')
    ingredients, recipes, instances, feedback = (keyed(state[table], table) for table in TABLES)
    person_ids = set(person_ids)
    for row in ingredients.values():
        require(text(row.get('name')) and row.get('lifecycle') in LIFECYCLES,
                'Invalid ingredient name or lifecycle')
        text_list(row.get('aliases'), 'Ingredient aliases')
        provenance(row)
        validate_archive(row)
        for term in sequence(row.get('dietary_terms', []), 'Explicit ingredient dietary terms'):
            require(text(term.get('term')), 'Invalid dietary term')
            provenance(term)

    for key, row in recipes.items():
        if row.get('kind') == 'draft':
            continue
        require(row.get('kind') == 'recipe' and row.get('lifecycle') in LIFECYCLES,
                f'Invalid recipe {key}')
        text_list(row.get('aliases'), 'Recipe aliases')
        provenance(row)
        revisions = keyed(row['revisions'], f'Revisions for {key}')
        require(revisions and next(reversed(revisions)) == row.get('current_revision_id'),
                f'Invalid current revision for {key}')
        validate_archive(row)
        latest = None
        past_requirements = set()
        removed_requirements = set()
        for revision in revisions.values():
            validate_revision(revision, ingredients)
            require(revision.get('supersedes_revision_id') == (latest['id'] if latest else None),
                    f'Invalid revision predecessor for {key}')
            if latest is not None:
                stable_fields = ('parent_ref', 'source', 'rationale', 'cooking_ref')
                require(all(revision.get(field) == latest.get(field) for field in stable_fields)
                        and timestamp(revision['created_at']) >= timestamp(latest['created_at'])
                        and text(revision.get('correction_reason')),
                        f'Invalid lineage, source or correction for {key}')
            requirement_ids = {item['id'] for item in revision['requirements']}
            removed_requirements.update(past_requirements - requirement_ids)
            require(not removed_requirements & requirement_ids, f'Reused requirement ID for {key}')
            past_requirements = requirement_ids
            latest = revision

    for row in recipes.values():
        if row['kind'] == 'recipe':
            validate_family(row, recipes, instances)
    for row in instances.values():
        validate_instance(row, recipes, ingredients, person_ids)
    for row in feedback.values():
        validate_feedback(row, recipes, instances, person_ids)
    for row in feedback.values():
        validate_feedback_resolution(row, feedback)
    for row in recipes.values():
        if row['kind'] == 'draft':
            validate_draft(row, recipes, ingredients, instances, feedback, person_ids)



def revision_ref(recipe_id, revision_id):
    return {'kind': 'recipe-revision', 'id': recipe_id, 'revision_id': revision_id}


def exact_name_matches(state, table, new_id, name, aliases):
    names = {normalize(value) for value in [name, *aliases]}
    matches = []
    for row in state[table]:
        if row.get('kind') == 'draft' or row['id'] == new_id:
            continue
        current_name = row['revisions'][-1]['name'] if table == 'recipes' else row['name']
        if names.intersection(normalize(value) for value in [current_name, *row['aliases']]):
            matches.append(row['id'])
    return sorted(matches)


def add_recipe(state, data, *, variant):
    recipes = keyed(state['recipes'], 'Recipes')
    revision = deepcopy(data['revision'])
    key = data['recipe_id']
    aliases = deepcopy(data.get('aliases', []))
    require(slug(key) and key not in recipes, f'Invalid or existing recipe ID {key}')
    require(('parent_ref' in revision) == variant, 'Recipe operation must match lineage')
    family_id = key
    if variant:
        parent_ref = revision['parent_ref']
        revision_from(recipes, parent_ref)
        family_id = recipes[parent_ref['id']]['family_id']
    matches = exact_name_matches(state, 'recipes', key, revision['name'], aliases)
    require(not matches or data.get('confirmed_distinct') is True,
            f'Review recipe duplicate candidates first: {matches}')
    state['recipes'].append({
        'id': key, 'kind': 'recipe', 'lifecycle': 'active', 'family_id': family_id,
        'aliases': aliases, 'revisions': [revision], 'current_revision_id': revision['id'],
        'provenance': deepcopy(revision['provenance']),
    })


def archive(row, data):
    require(row.get('lifecycle') == 'active', f'Expected active record {row["id"]}')
    timestamp(data['archived_at'])
    provenance(data)
    row.update(lifecycle='archived', archived_at=data['archived_at'],
               archive_provenance=deepcopy(data['provenance']))


def revise_recipe(recipe, data):
    require(recipe.get('kind') == 'recipe' and recipe['lifecycle'] == 'active',
            'Expected an active recipe')
    previous = recipe['revisions'][-1]
    revision = deepcopy(data['revision'])
    for field in ('parent_ref', 'source', 'rationale', 'cooking_ref'):
        if field in previous and field not in revision:
            revision[field] = deepcopy(previous[field])
    revision.update(supersedes_revision_id=previous['id'], correction_reason=data['correction_reason'])
    recipe['revisions'].append(revision)
    recipe['current_revision_id'] = revision['id']


def close_draft(draft, data, *, resolved):
    require(draft.get('kind') == 'draft' and draft['status'] == 'pending', 'Expected a pending draft')
    provenance(data)
    draft['resolved_at'] = data['resolved_at']
    draft['provenance'].extend(deepcopy(data['provenance']))
    draft['status'] = 'resolved' if resolved else 'dismissed'
    if resolved:
        draft['resolution_ref'] = deepcopy(data['resolution_ref'])


def promote_cooking(state, data):
    require(data.get('confirmed') is True, 'Promotion requires an explicit request')
    instance = keyed(state['cooking-instances'], 'Cooking instances')[data['cooking_id']]
    revision = deepcopy(data['revision'])
    require(not {'parent_ref', 'rationale', 'cooking_ref'} & revision.keys(),
            'Promotion derives lineage from the cooking instance')
    revision.update(parent_ref=deepcopy(instance['recipe_ref']), rationale=data['rationale'],
                    cooking_ref={'kind': 'cooking-instance', 'id': instance['id']})
    add_recipe(state, {**data, 'revision': revision}, variant=True)


def append_feedback(state, row):
    if 'cooking_ref' in row and 'recipe_ref' not in row:
        key = checked_ref(row['cooking_ref'], 'cooking-instance')
        instance = keyed(state['cooking-instances'], 'Cooking instances')[key]
        row['recipe_ref'] = deepcopy(instance['recipe_ref'])
    state['feedback'].append(row)


def reconcile_feedback(state, data):
    draft = keyed(state['feedback'], 'Feedback')[data['draft_id']]
    require(draft['status'] == 'draft' and 'resolution_ref' not in draft, 'Expected unresolved feedback')
    provenance(data)
    row = deepcopy(draft)
    row.update(id=data['feedback_id'], status='recorded', person_ref=deepcopy(data['person_ref']))
    row['provenance'].extend(deepcopy(data['provenance']))
    for field in ('recipe_ref', 'cooking_ref', 'uncertainty'):
        if field in data:
            row[field] = deepcopy(data[field])
    if 'cooking_ref' in data and 'recipe_ref' not in data:
        row.pop('recipe_ref', None)
    append_feedback(state, row)
    draft.update(resolution_ref={'kind': 'feedback', 'id': row['id']}, resolved_at=data['resolved_at'])


def transition(state, person_ids, operation, *, expected_digest, **data):
    """Propose one change without altering the supplied snapshot or files."""
    person_ids = set(person_ids)
    validate(state, person_ids)
    require(expected_digest == digest(state), 'Stale recipe proposal base')
    result = deepcopy(state)
    if operation == 'add-ingredient':
        row = deepcopy(data['ingredient'])
        matches = exact_name_matches(result, 'ingredients', row['id'], row['name'], row['aliases'])
        require(not matches or data.get('confirmed_distinct') is True,
                f'Review ingredient duplicate candidates first: {matches}')
        row['lifecycle'] = 'active'
        result['ingredients'].append(row)
    elif operation == 'archive-ingredient':
        archive(keyed(result['ingredients'], 'Ingredients')[data['ingredient_id']], data)
    elif operation in {'create-recipe', 'create-variant'}:
        require('cooking_ref' not in data['revision'], 'Use explicit cooking promotion')
        add_recipe(result, data, variant=operation == 'create-variant')
    elif operation in {'revise-recipe', 'archive-recipe'}:
        row = keyed(result['recipes'], 'Recipes')[data['recipe_id']]
        if operation == 'revise-recipe':
            revise_recipe(row, data)
        else:
            archive(row, data)
    elif operation == 'capture':
        row = deepcopy(data['capture'])
        row.update(kind='draft', status='pending')
        result['recipes'].append(row)
    elif operation in {'reconcile-draft', 'dismiss-draft'}:
        row = keyed(result['recipes'], 'Recipes')[data['draft_id']]
        close_draft(row, data, resolved=operation == 'reconcile-draft')
    elif operation == 'record-cooking':
        result['cooking-instances'].append(deepcopy(data['instance']))
    elif operation == 'record-feedback':
        row = deepcopy(data['feedback'])
        require(not {'resolution_ref', 'resolved_at'} & row.keys(), 'Use feedback reconciliation')
        append_feedback(result, row)
    elif operation == 'reconcile-feedback':
        reconcile_feedback(result, data)
    elif operation == 'promote-cooking':
        promote_cooking(result, data)
    else:
        raise ValueError(f'Unknown recipe operation {operation}')
    validate(result, person_ids)
    return result


def feedback_for(state, *, recipe_ref=None, person_id=None, cooking_id=None, include_drafts=False):
    """Derive a reverse view without broadening feedback to a recipe family."""
    if recipe_ref is not None:
        resolve_revision(state, recipe_ref)
    return [deepcopy(row) for row in state['feedback']
            if (row['status'] == 'recorded' or include_drafts)
            and (recipe_ref is None or row.get('recipe_ref') == recipe_ref)
            and (person_id is None or row.get('person_ref') == {'kind': 'person', 'id': person_id})
            and (cooking_id is None or row.get('cooking_ref') == {'kind': 'cooking-instance', 'id': cooking_id})]


def selection_candidates(state, contexts=(), *, private=False):
    """Review active revisions against transient, privately confirmed People facts."""
    candidates = []
    if private:
        contexts = list(contexts)
        restrictions = [context['confirmed_restrictions'] for context in contexts]
        subjects = {normalize(fact['subject']): fact['subject']
                    for group in restrictions for fact in group}
        ingredients = keyed(state['ingredients'], 'Ingredients')
    for recipe in sorted(state['recipes'], key=lambda row: row['id']):
        if recipe.get('lifecycle') != 'active':
            continue
        revision = recipe['revisions'][-1]
        candidate = {'recipe_ref': revision_ref(recipe['id'], revision['id']), 'name': revision['name']}
        if private:
            conflicts, unresolved = [], []
            for row in revision['requirements']:
                ref = row['ingredient_ref']
                if ref['kind'] == 'unresolved-ingredient' or row['interpretation'] == 'ambiguous':
                    unresolved.append(row['id'])
                if ref['kind'] == 'ingredient':
                    ingredient = ingredient_from(ingredients, ref)
                    explicit_terms = [entry['term'] for entry in ingredient.get('dietary_terms', [])]
                    labels = [ingredient['name'], *ingredient['aliases'], *explicit_terms]
                    for key in sorted({normalize(label) for label in labels} & subjects.keys()):
                        conflicts.append({'term': subjects[key], 'requirement_id': row['id']})
            candidate.update(potential_conflicts=conflicts, unresolved_ingredients=unresolved)
        candidates.append(candidate)
    output = {'candidates': candidates, 'requires_confirmation': True}
    if private:
        information = 'unknown'
        if any(restrictions):
            partial = not all(restrictions) or any(
                context.get('has_unconfirmed_restrictions') is not False for context in contexts)
            information = 'partial' if partial else 'confirmed'
        output['restriction_information'] = information
    return output


def canonical_person_ids(personal):
    """Verify only canonical identity records, independent of the discovery index."""
    from personal.people.dietary import verify_person

    people = set()
    for file in sorted((personal / 'people').glob('*.json')):
        try:
            people.add(verify_person(personal, file.stem)['id'])
        except ValueError:
            continue
    return people


def cli_output(args, state, person_ids):
    if args.command == 'validate':
        return {'valid': True, 'digest': digest(state)}
    if args.command in {'find-recipe', 'find-ingredient'}:
        table = 'recipes' if args.command == 'find-recipe' else 'ingredients'
        return find(state, table, args.value, include_archived=args.history)
    if args.command == 'revision':
        return resolve_revision(state, revision_ref(args.value, args.revision_id))
    if args.command == 'drafts':
        return [row for row in state['recipes'] if row['kind'] == 'draft'
                and (args.history or row['status'] == 'pending')]
    if args.command == 'feedback':
        require(args.value is None or args.value in person_ids, f'Unverified person {args.value}')
        return feedback_for(state, person_id=args.value, include_drafts=args.history)
    if args.command == 'cooking':
        return keyed(state['cooking-instances'], 'Cooking instances')[args.value]
    if args.command == 'select':
        contexts = []
        if args.private and args.person_id:
            from personal.people.dietary import selection_context

            contexts = [selection_context(args.personal, person_id) for person_id in args.person_id]
        return selection_candidates(state, contexts, private=args.private)
    request = read_json(Path(args.value))
    updated = transition(state, person_ids, request.pop('operation'), **request)
    return {'base_digest': digest(state), 'documents': {
        f'{table}.json': {'schema_version': 1, 'records': rows}
        for table, rows in updated.items() if rows != state[table]
    }}


def main():
    folder = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--folder', type=Path, default=folder, help='Recipes snapshot folder')
    parser.add_argument('--personal', type=Path, default=folder.parent, help='Personal workspace folder')
    commands = parser.add_subparsers(dest='command', required=True)
    for command in ('find-recipe', 'find-ingredient'):
        find_command = commands.add_parser(command)
        find_command.add_argument('value')
        find_command.add_argument('--history', action='store_true')
    for command in ('drafts', 'feedback'):
        history_command = commands.add_parser(command)
        history_command.add_argument('--history', action='store_true')
        if command == 'feedback':
            history_command.add_argument('value', nargs='?', help='Verified person ID')
    for command in ('revision', 'cooking', 'transition'):
        value_command = commands.add_parser(command)
        value_command.add_argument('value', help='Request JSON file' if command == 'transition' else 'ID')
        if command == 'revision':
            value_command.add_argument('revision_id')
    commands.add_parser('validate')
    select = commands.add_parser('select')
    select.add_argument('--private', action='store_true')
    select.add_argument('--person-id', action='append')
    args = parser.parse_args()
    if args.command == 'select' and args.person_id and not args.private:
        parser.error('Person IDs are accepted only for private selection')
    try:
        state = load(args.folder)
        people = canonical_person_ids(args.personal)
        validate(state, people)
        print(json.dumps(cli_output(args, state, people), indent=2, ensure_ascii=False, allow_nan=False))
    except (AttributeError, KeyError, OSError, TypeError, ValueError) as error:
        parser.exit(1, f'{error}\n')


if __name__ == '__main__':
    if not __package__:
        sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    main()
