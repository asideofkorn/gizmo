"""Bounded, operator-pinned evidence and coverage for directed extraction."""
from calendar import month_abbr, month_name
import copy
from datetime import date
import json
import re

import entity_domain


SCOPE_OPTIONS = ('context_sources', 'subject_entity', 'coverage_targets')
MAX_CONTEXT_SPANS = 4
MAX_CONTEXT_LINES = 16
MAX_CONTEXT_CHARACTERS = 4_000
MAX_COVERAGE_TARGETS = 64
TARGET_ID = re.compile(r'[a-z][a-z0-9_-]{0,63}\Z')
YEAR = re.compile(r'\b[12][0-9]{3}\b')


def _same_source(left, right):
    return all(left[key] == right[key] for key in ('source_id', 'revision'))


def _contains(bound, source):
    from evolution import locator_span

    low, high = locator_span(bound['locator'])
    start, end = locator_span(source['locator'])
    return _same_source(bound, source) and low <= start <= end <= high


def _available(engine, sources, *, include_content=False):
    if not sources:
        return []
    evidence = engine._sources(sources, include_content=include_content)
    if any(item['availability'] != 'available' for item in evidence):
        raise ValueError('Bound extraction context or source evidence is unavailable.')
    return evidence


def scope(engine, work_type, sources, *, context_sources=None, subject_entity=None, coverage_targets=None):
    """Validate additional scope at admission, leaving legacy assignments untouched."""
    from evolution import locator_span

    if context_sources is None and subject_entity is None and coverage_targets is None:
        return {}
    if work_type != 'claim-extract':
        raise ValueError('Evidence scope options apply only to claim-extract work.')
    scope = {}
    if subject_entity is not None:
        if not isinstance(subject_entity, str) or not subject_entity.startswith('ent-'):
            raise ValueError('Subject selection requires an existing entity handle.')
        pin = engine._entity_status({'subject': subject_entity, 'value': None})[subject_entity]
        if pin['canonical'] is None:
            raise ValueError('Subject selection requires an existing entity handle.')
        scope.update(subject_entity=subject_entity, subject_pin=pin)
    if context_sources is not None:
        if not isinstance(context_sources, list) or not 1 <= len(context_sources) <= MAX_CONTEXT_SPANS:
            raise ValueError(f'Provide 1–{MAX_CONTEXT_SPANS} contextual source bindings.')
        evidence = _available(engine, context_sources, include_content=True)
        if any(not any(_same_source(item, source) for source in sources) for item in evidence):
            raise ValueError('Context must share the pinned document and revision of assigned fact evidence.')
        spans = [locator_span(item['locator']) for item in evidence]
        if (sum(end - start + 1 for start, end in spans) > MAX_CONTEXT_LINES
                or sum(len(item['content']) for item in evidence) > MAX_CONTEXT_CHARACTERS):
            raise ValueError('Context exceeds its 16-line or 4,000-character budget.')
        scope['context_sources'] = copy.deepcopy(context_sources)
    if coverage_targets is not None:
        if not isinstance(coverage_targets, list) or not 1 <= len(coverage_targets) <= MAX_COVERAGE_TARGETS:
            raise ValueError(f'Provide 1–{MAX_COVERAGE_TARGETS} coverage targets.')
        seen = set()
        for row in coverage_targets:
            if not isinstance(row, dict) or set(row) != {'target_id', 'description', 'source'}:
                raise ValueError('Coverage targets require target_id, description and source binding.')
            target_id = row['target_id']
            if not isinstance(target_id, str) or not TARGET_ID.fullmatch(target_id) or target_id in seen:
                raise ValueError('Coverage target identifiers must be unique lowercase identifiers.')
            description = row['description']
            if not isinstance(description, str) or not description.strip() or len(description) > 300:
                raise ValueError('Provide a coverage target description of at most 300 characters.')
            source = row['source']
            if (not isinstance(source, dict) or set(source) != {'source_id', 'revision', 'locator'}
                    or not any(_contains(bound, source) for bound in sources)):
                raise ValueError('Coverage targets must be inside assigned fact evidence.')
            seen.add(target_id)
        scope['coverage_targets'] = copy.deepcopy(coverage_targets)
    return scope


def check_subject(engine, inputs):
    subject = inputs.get('subject_entity')
    if subject is not None:
        current = engine._entity_status({'subject': subject, 'value': None})[subject]
        if current != inputs['subject_pin']:
            raise ValueError('Pinned extraction subject identity changed; request a newly authorized assignment.')
    return subject


def context(engine, inputs):
    """Return only explicitly assigned fact evidence and its separate context."""
    check_subject(engine, inputs)
    result = {key: copy.deepcopy(value) for key, value in inputs.items() if key != 'subject_pin'}
    result['source_evidence'] = _available(engine, inputs['sources'], include_content=True)
    result['context_evidence'] = _available(engine, inputs.get('context_sources'), include_content=True)
    if len(json.dumps(result, ensure_ascii=False)) > 120_000:
        raise ValueError('Assignment exceeds the bounded worker context budget; narrow evidence before retrying.')
    return result


def output_schema(base):
    schema = copy.deepcopy(base)
    claim = schema['properties']['claims']['items']['properties']
    claim['claim_date'] = {
        'type': 'object', 'additionalProperties': False, 'required': ['month', 'day', 'year'],
        'description': 'A literal calendar date for the asserted event. Use null year when assigned evidence is missing or conflicts. Preserve time, timezone and qualifiers in value.',
        'properties': {
            'month': {'type': 'integer', 'minimum': 1, 'maximum': 12},
            'day': {'type': 'integer', 'minimum': 1, 'maximum': 31},
            'year': {'type': ['integer', 'null'], 'minimum': 1000, 'maximum': 2999},
        },
    }
    schema['properties']['coverage'] = {
        'type': 'array', 'maxItems': MAX_COVERAGE_TARGETS,
        'items': {
            'type': 'object', 'additionalProperties': False, 'required': ['target_id', 'disposition'],
            'properties': {
                'target_id': {'type': 'string', 'pattern': TARGET_ID.pattern.replace(r'\Z', '$')},
                'disposition': {'enum': ['represented', 'excluded', 'unresolved']},
                'claim_index': {'type': 'integer', 'minimum': 0, 'maximum': 31},
                'reason': {'type': 'string', 'maxLength': 300},
            },
            'description': 'Map represented targets to a zero-based claim index with a citation covering the target. Explain excluded or unresolved targets. Undeclared or unreported targets are never treated as covered.',
        },
    }
    return schema


def normalize_claim(engine, inputs, claim, subject):
    """Normalize optional date metadata and keep fact and context citations distinct."""
    if subject is not None and claim['subject'] != subject:
        raise ValueError('Extraction must use its assigned subject entity handle.')
    if 'claim_date' not in claim:
        return claim, None
    requested_date = claim['claim_date']
    if not isinstance(requested_date, dict) or set(requested_date) != {'month', 'day', 'year'}:
        raise ValueError('A claim date requires month, day and year (null if unresolved).')
    month, day, year = (requested_date[key] for key in ('month', 'day', 'year'))
    if (type(month) is not int or type(day) is not int
            or (year is not None and (type(year) is not int or not 1000 <= year <= 2999))):
        raise ValueError('Invalid full or partial claim date.')
    # A leap year validates a partial February 29 without assigning an actual year.
    try:
        calendar = date(year if year is not None else 2000, month, day)
    except ValueError:
        raise ValueError('Invalid full or partial claim date.') from None

    fact = _available(engine, claim['sources'], include_content=True)
    direct_years = {int(token) for item in fact for token in YEAR.findall(item['content'])}
    selected_context = [source for source in inputs.get('context_sources', [])
                        if source not in claim['sources'] and any(_same_source(source, item) for item in fact)]
    contextual = _available(engine, selected_context, include_content=True)
    # Prefer direct evidence. A different year elsewhere in a source is not a conflict
    # when the exact fact span states its own year.
    if direct_years:
        usable_years = direct_years
        selected_context = []
    else:
        usable_years = {int(token) for item in contextual for token in YEAR.findall(item['content'])}
    if year is not None and usable_years != {year}:
        raise ValueError('Date year is missing or conflicting in assigned evidence; use a partial claim date.')
    status = ('year_in_fact_span' if direct_years else 'year_in_context') if year is not None else (
        'conflicting_year' if len(usable_years) > 1 else 'missing_year' if not usable_years else 'unresolved_year')
    metadata = {**requested_date, 'status': status, 'context_sources': selected_context}
    if year is not None:
        metadata['date'] = calendar.isoformat()
    result = {key: value for key, value in claim.items() if key != 'claim_date'}
    result['sources'] = list(result['sources'])
    for source in selected_context:
        if source not in result['sources']:
            result['sources'].append(source)
    return result, metadata



_DATE_FIELDS = {'date', 'start_date', 'end_date', 'year', 'month', 'day', 'timezone', 'time_zone'}


def _date_value_fields(value, prefix=()):
    """Collect explicitly named calendar fields without reinterpreting arbitrary text."""
    if not isinstance(value, dict):
        return {}
    fields = {}
    for key, item in value.items():
        path = (*prefix, key)
        if key in _DATE_FIELDS:
            fields[path] = item
        else:
            fields.update(_date_value_fields(item, path))
    return fields


def _calendar_marker(month, day):
    # Recognize common month/day spellings when supporting spans narrow. Exact
    # retained scopes work for other spellings and languages.
    name = rf'(?:{re.escape(month_name[month])}|{re.escape(month_abbr[month])}\.?)'
    number = rf'0?{day}(?:st|nd|rd|th)?'
    return re.compile(rf'\b(?:{name}\s+{number}|{number}\s+{name}|0?{month}[-/.]0?{day})\b', re.IGNORECASE)


def preserve_repair_date(engine, previous, replacement):
    """Revalidate unchanged scoped date evidence against a repair's reviewed citations."""
    saved = previous.get('date_evidence')
    if saved is None:
        return None
    message = 'Repair would change pinned date evidence; retain its supporting citations or request newly scoped extraction.'
    if (any(previous.get(key) != replacement.get(key)
            for key in ('subject', 'predicate', 'effective_from', 'effective_to'))
            or _date_value_fields(previous['value']) != _date_value_fields(replacement['value'])):
        raise ValueError(message)

    original_context = saved['context_sources']
    original_facts = [source for source in previous['sources'] if source not in original_context] or previous['sources']
    markers = _calendar_marker(saved['month'], saved['day'])
    retained_facts = []
    retained_context = []
    for original in original_facts:
        matches = [source for source in replacement['sources'] if _contains(original, source)]
        if original not in matches and not any(markers.search(item['content']) for item in
                                               _available(engine, matches, include_content=True)):
            raise ValueError(message)
        retained_facts.extend(source for source in matches if source not in retained_facts)
    for original in original_context:
        matches = [source for source in replacement['sources'] if _contains(original, source)]
        if not matches:
            raise ValueError(message)
        retained_context.extend(source for source in matches if source not in retained_context)
    claim_date = {key: saved[key] for key in ('month', 'day', 'year')}
    try:
        _, verified = normalize_claim(engine, {'context_sources': retained_context},
                                      {**replacement, 'sources': retained_facts, 'claim_date': claim_date}, None)
    except ValueError as error:
        raise ValueError(message) from error
    if verified['status'] != saved['status']:
        raise ValueError(message)
    return verified

def coverage(inputs, claims, reports):
    """Account for operator-declared targets without claiming semantic completeness."""
    targets = {row['target_id']: row for row in inputs.get('coverage_targets', [])}
    if not isinstance(reports, list) or len(reports) > MAX_COVERAGE_TARGETS:
        raise ValueError('Coverage must be a bounded list of target dispositions.')
    decided = {}
    for report in reports:
        if not isinstance(report, dict):
            raise ValueError('Invalid coverage disposition.')
        target_id = report.get('target_id')
        if not isinstance(target_id, str) or target_id not in targets or target_id in decided:
            raise ValueError('Coverage must refer to distinct assigned target identifiers.')
        disposition = report.get('disposition')
        if disposition == 'represented':
            index = report.get('claim_index')
            if (set(report) != {'target_id', 'disposition', 'claim_index'} or type(index) is not int
                    or not 0 <= index < len(claims)
                    or not any(_contains(source, targets[target_id]['source']) for source in claims[index]['sources'])):
                raise ValueError('A represented target requires a claim with a covering fact citation.')
        elif disposition in ('excluded', 'unresolved'):
            reason = report.get('reason')
            if (set(report) != {'target_id', 'disposition', 'reason'} or not isinstance(reason, str)
                    or not reason.strip() or len(reason) > 300):
                raise ValueError('An excluded or unresolved target requires a bounded reason.')
        else:
            raise ValueError('Invalid coverage disposition.')
        decided[target_id] = report
    rows = [{**target, **decided.get(target_id, {'disposition': 'omitted'})}
            for target_id, target in targets.items()]
    counts = {status: sum(row['disposition'] == status for row in rows)
              for status in ('represented', 'excluded', 'unresolved', 'omitted')}
    status = ('not_assessed' if not targets else 'gaps' if counts['unresolved'] or counts['omitted']
              else 'declared_targets_accounted_for')
    return {'status': status, 'counts': counts, 'targets': rows, 'outside_declared_scope': 'not_assessed',
            'semantic_verification': 'not_established'}


def subject_selection(state, subjects, label):
    """Select an existing handle by ID or exact scope name; do not guess among cohorts."""
    if not isinstance(label, str) or not label:
        return None
    if label.startswith('ent-'):
        canonical = entity_domain.canonical(state, label)
        if canonical is None:
            return None
        row = state['entities'][canonical]
        return {'status': 'selected', 'entity_id': canonical, 'label': row['label']}
    candidates = entity_domain.candidates(state, names=[label], pool=subjects)
    exact = [{'entity_id': row['entity_id'], 'label': row['label']} for row in candidates if 'exact' in row['reasons']]
    if len(exact) == 1:
        return {'status': 'selected', **exact[0]}
    if exact:
        return {'status': 'ambiguous', 'candidates': exact}
    return None
