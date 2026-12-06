"""Deterministic MCP-only replay. Fictional corpus; no model or personal workspace.

prepare freezes a disposable Git corpus and independent oracle. run consumes it
without writes (except noncanonical operational telemetry). Process-cold means a
fresh server, not a flushed OS cache. Warm and concurrent use that same process.
"""
import argparse
import asyncio
from collections import defaultdict
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import platform
import statistics
import subprocess
import sys
import time

import gizmo_core
sys.path.insert(0, str(gizmo_core.RUNTIME))
from core import Core
from evolution import Evolution
import gateway
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


def git(root, *args):
    return subprocess.run(['git', '-C', str(root), *args], check=True, capture_output=True).stdout.decode().strip()


def prepare(root):
    root.mkdir(parents=True, exist_ok=False)
    (root / '.gizmo-workspace').touch()
    git(root, 'init', '-q'); git(root, 'add', '.')
    git(root, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', 'Synthetic seed')
    c = Core(root, writable=True)
    e = Evolution(root, writable=True, can_execute=True)
    def source(op, title, body, coverage='full', kind='observation'):
        r = c.capture_input(op, title, kind, body, coverage, 'Fictional faculty', '2032-02-01',
                            ['synthetic'], c.store.read()[0], source_url=body if coverage == 'reference' else None)
        return {'source_id': r['result']['source_id'], 'revision': r['revision'], 'locator': 'line 1'}
    note = source('src-note', 'Cedar strategy reading', 'Cedar advantage needs a benefit and a durable barrier.\nVirality describes acquisition, not customer network value.')
    course = source('src-course', 'Cedar Design 2032', 'Cedar Design, February 2032 cohort.\nNext session is February 8, 2032 at 09:00 UTC.\nAsk Morgan on the course forum.')
    other = source('src-other', 'Cedar Design 2033', 'Cedar Design, February 2033 cohort.\nNext session is February 9, 2033 at 10:00 UTC.')
    contact = source('src-contacts', 'Cedar contacts', 'Avery is a designer. Quinn is an engineer. These are undated self-reports; current roles are unverified.')
    recipe = source('src-recipe', 'Apricot Moon Pudding', 'Ingredients: apricots, milk, rice.\nSimmer rice in milk; fold in apricots.', 'excerpt', 'recipe')
    reference = source('src-reference', 'Cloudberry Tarts', 'https://example.invalid/tarts', 'reference', 'recipe')
    large = source('src-large', 'Historical role tracker', '\n'.join(f'Row {i}: Example role, historic saved label; current availability unverified.' for i in range(1200)))
    e.bootstrap_domain('boot', 'study', {'predicates': {
        'principle': {'value_type': 'string', 'cardinality': 'many', 'temporal': False},
        'session': {'value_type': 'string', 'cardinality': 'one', 'temporal': False},
    }}, 'Fictional benchmark contract', e.store.read()[0])
    def claim(op, subject, predicate, value, binding):
        return e.capture_claim(op, 'study', subject, predicate, value, [binding], e.store.read()[0])['result']['claim_id']
    principle = claim('claim-main', 'Cedar strategy', 'principle', 'Advantage needs a benefit and a durable barrier.', note)
    claim('claim-viral', 'Cedar strategy', 'principle', 'Virality is acquisition, not customer network value.', {**note, 'locator': 'line 2'})
    claim('claim-course', 'Cedar Design 2032', 'session', '2032-02-08 at 09:00 UTC; saved schedule only.', {**course, 'locator': 'line 2'})
    claim('claim-other', 'Cedar Design 2033', 'session', '2033-02-09 at 10:00 UTC; saved schedule only.', {**other, 'locator': 'line 2'})
    for i in range(20):
        claim(f'distractor-{i}', f'Example topic {i}', 'principle', f'Unrelated process note {i}.', note)
    conflict_a = claim('conflict-a', 'Ambiguous workshop', 'session', 'March 2', note)
    conflict_b = claim('conflict-b', 'Ambiguous workshop', 'session', 'March 3', note)
    c.capture_observation('obs-contacts', 'contacts', 'Cedar contacts',
        'Avery is a designer. Quinn is an engineer. Undated self-reports; current roles unverified.',
        [contact['source_id']], c.store.read()[0])
    calls = [
        {'id': 'discovery', 'tool': 'discover_evolution', 'args': {'include_details': False}, 'contains': ['study']},
        {'id': 'natural', 'tool': 'query_domain', 'args': {'domain': 'study', 'query': 'What makes Cedar advantage durable?', 'evidence_format': 'compact_v1'},
         'contains': [principle, 'benefit and a durable barrier', note['source_id']],
         'required_claims': [{'claim_id': principle, 'value': 'Advantage needs a benefit and a durable barrier.', 'citation': note}]},
        {'id': 'exact', 'tool': 'query_domain', 'args': {'domain': 'study', 'query': principle}, 'contains': [principle, note['source_id']],
         'required_claims': [{'claim_id': principle, 'value': 'Advantage needs a benefit and a durable barrier.', 'citation': note}]},
        {'id': 'expansion', 'tool': 'get_context', 'args': {'domain': 'inputs', 'query': course['source_id']},
         'contains': ['February 2032 cohort', 'February 8, 2032', 'Fictional faculty']},
        {'id': 'ambiguity', 'tool': 'query_domain', 'args': {'domain': 'study', 'query': 'March 2'},
         'contains': [conflict_a, 'cardinality_conflict'], 'not_in_matches': [conflict_a, conflict_b]},
        {'id': 'missing', 'tool': 'get_context', 'args': {'domain': 'contacts', 'query': 'referral'}, 'status': 'no_match', 'match_count': 0},
        {'id': 'contacts', 'tool': 'get_context', 'args': {'domain': 'contacts', 'query': 'Who are my Cedar contacts and what are their roles?'},
         'contains': ['Avery', 'Quinn', 'Undated', 'unverified']},
        {'id': 'large', 'tool': 'get_context', 'args': {'domain': 'inputs', 'query': large['source_id']},
         'contains': ['Row 1199', 'historic saved label', 'current availability unverified']},
        {'id': 'recovery', 'tool': 'get_context', 'args': {'domain': 'contacts', 'query': 'Cedar'},
         'contains': ['Avery', 'Quinn'], 'phase': 'recovery'},
        {'id': 'saved_recipe', 'tool': 'get_context', 'args': {'domain': 'inputs', 'query': recipe['source_id']},
         'contains': ['Ingredients: apricots', 'excerpt']},
        {'id': 'reference', 'tool': 'get_context', 'args': {'domain': 'inputs', 'query': reference['source_id']},
         'contains': ['reference', 'example.invalid/tarts']},
    ]
    # Expectations above are authored from the fictional source, not learned from retrieval.
    manifest = {'fixture_version': 2, 'calls': calls, 'refs': git(root, 'show-ref'),
                'sources': {'large': large, 'course': course, 'recipe': recipe},
                'limitations': ['No model answer evaluation', 'OS filesystem cache not flushed', 'Small synthetic corpus']}
    (root.parent / (root.name + '.manifest.json')).write_text(json.dumps(manifest, indent=2) + '\n')


def restore(root):
    """Restore only the reviewed synthetic bundle, into a new directory."""
    fixture = Path(__file__).parent / 'fixtures'
    manifest_bytes = (fixture / 'manifest.json').read_bytes()
    manifest = json.loads(manifest_bytes)
    root.mkdir(parents=True, exist_ok=False)
    git(root, 'init', '-q', '--initial-branch=main')
    git(root, 'fetch', '-q', '--update-head-ok', str((fixture / 'synthetic.bundle').resolve()), '+refs/*:refs/*')
    git(root, 'reset', '--hard', 'HEAD')
    if git(root, 'show-ref') != manifest['refs']:
        raise ValueError('Synthetic restore refs do not match frozen manifest')
    (root.parent / (root.name + '.manifest.json')).write_bytes(manifest_bytes)


def grade(case, result):
    text = json.dumps(result.structuredContent, ensure_ascii=False)
    failures = [f'missing:{s}' for s in case.get('contains', []) if s not in text]
    if result.isError:
        failures.append('tool_error')
    doc = result.structuredContent or {}
    if 'status' in case and doc.get('status') != case['status']:
        failures.append('status')
    if 'match_count' in case and len(doc.get('matches', [])) != case['match_count']:
        failures.append('match_count')
    for expected in case.get('required_claims', []):
        rows = [r for r in doc.get('matches', []) if r.get('claim_id') == expected['claim_id']]
        if len(rows) != 1 or rows[0].get('value') != expected['value']:
            failures.append('wrong_or_missing_claim_value')
        elif not any(all(binding.get(k) == v for k, v in expected['citation'].items())
                     for binding in rows[0].get('evidence', [])):
            failures.append('wrong_or_missing_citation_binding')
    for claim in case.get('not_in_matches', []):
        if claim in json.dumps(doc.get('matches', [])):
            failures.append('conflict_presented_as_accepted')
    return failures


def summary(rows):
    out = {}
    for mode in ('process_cold', 'warm', 'concurrent'):
        group = [r for r in rows if r['mode'] == mode]
        if group:
            values = sorted(r['client_ms'] for r in group)
            out[mode] = {'n': len(values), 'median_ms': statistics.median(values), 'max_ms': max(values),
                         'p95_ms': values[int(.95 * len(values))] if len(values) >= 20 else None,
                         'p99_ms': values[int(.99 * len(values))] if len(values) >= 100 else None,
                         'quality_passes': sum(not r['failures'] for r in group),
                         'median_result_bytes': statistics.median(r['result_bytes'] for r in group)}
    return out


async def run(args):
    root = args.workspace.resolve()
    manifest_path = root.parent / (root.name + '.manifest.json')
    manifest = json.loads(manifest_path.read_text())
    if git(root, 'show-ref') != manifest['refs']:
        raise ValueError('Frozen fixture refs changed')
    output = {'method': 'Actual MCP SDK stdio; client wall time excludes process startup/initialize; no model',
              'runtime': sys.version, 'platform': platform.platform(), 'machine': platform.machine(),
              'code_digest': hashlib.sha256(b''.join(p.name.encode() + p.read_bytes() for p in sorted(gizmo_core.RUNTIME.glob('*.py')))).hexdigest(),
              'fixture_sha256': hashlib.sha256(manifest_path.read_bytes()).hexdigest(),
              'fixture_refs': manifest['refs'], 'samples': args.samples, 'concurrency': args.concurrency,
              'metrics_enabled': not args.no_metrics, 'complete': False,
              'hardware': {'logical_cpus': os.cpu_count(), 'cpu': platform.processor()}, 'cases': {}}
    for case in manifest['calls']:
        rows, metrics = [], []
        for repeat in range(args.samples):
            metric_path = root / '.git/gizmo-core/metrics.jsonl'
            started_at = time.time()
            env = {**os.environ, 'GIZMO_CALL_LOG': 'off', 'GIZMO_REQUEST_METRICS': 'off' if args.no_metrics else 'on'}
            params = StdioServerParameters(command=sys.executable, args=[str(Path(gateway.__file__)), '--workspace', str(root), 'serve'], env=env)
            with open(os.devnull, 'w') as err:
                async with stdio_client(params, errlog=err) as streams, ClientSession(*streams) as client:
                    await client.initialize()
                    async def one(mode):
                        start = time.perf_counter()
                        result = await client.call_tool(case['tool'], case['args'])
                        candidates = (result.structuredContent or {}).get('matches', []) + (result.structuredContent or {}).get('provisional', [])
                        ranks = {expected['claim_id']: next((i + 1 for i, item in enumerate(candidates) if item.get('claim_id') == expected['claim_id']), None)
                                 for expected in case.get('required_claims', [])}
                        rows.append({'candidate_count': len(candidates), 'required_evidence_ranks': ranks, 'mode': mode, 'client_ms': (time.perf_counter() - start) * 1000,
                                     'result_bytes': len(result.model_dump_json(by_alias=True, exclude_none=True).encode()),
                                     'failures': grade(case, result)})
                    await one('process_cold')
                    await one('warm')
                    await asyncio.gather(*(one('concurrent') for _ in range(args.concurrency)))
                    # Drain is asynchronous; poll the local sink before process shutdown.
                    if not args.no_metrics:
                        for _ in range(100):
                            observed = {}
                            for path in (metric_path.with_name('metrics.previous.jsonl'), metric_path):
                                if not path.exists():
                                    continue
                                for line in path.read_bytes().splitlines():
                                    try:
                                        row = json.loads(line)
                                        stamp = row['ts'] if isinstance(row['ts'], (int, float)) else datetime.fromisoformat(row['ts']).timestamp()
                                        if stamp >= started_at:
                                            observed[row['request_id']] = (stamp, row)
                                    except (ValueError, KeyError):
                                        continue  # A concurrent append may leave an incomplete final line.
                            if len(observed) == 2 + args.concurrency:
                                ordered = [row for stamp, row in sorted(observed.values(), key=lambda item: item[0])]
                                for i, row in enumerate(ordered):
                                    row['benchmark_mode'] = 'process_cold' if i == 0 else 'warm' if i == 1 else 'concurrent'
                                metrics.extend(ordered)
                                break
                            await asyncio.sleep(.01)
                        else:
                            raise RuntimeError('Missing terminal metrics')
        output['cases'][case['id']] = {'tool': case['tool'], 'phase': case.get('phase', 'first_pass'),
                                      'summary': summary(rows), 'rows': rows, 'metrics': metrics}
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(output, indent=2) + '\n')
        print(case['id'], output['cases'][case['id']]['summary'], flush=True)
    if git(root, 'show-ref') != manifest['refs']:
        raise ValueError('Read benchmark changed fixture refs')
    output['complete'] = True
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(output, indent=2) + '\n')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['prepare', 'restore', 'run'])
    parser.add_argument('--workspace', type=Path, required=True)
    parser.add_argument('--out', type=Path)
    parser.add_argument('--samples', type=int, default=5)
    parser.add_argument('--concurrency', type=int, default=3)
    parser.add_argument('--no-metrics', action='store_true')
    args = parser.parse_args()
    if args.action == 'prepare':
        prepare(args.workspace)
    elif args.action == 'restore':
        restore(args.workspace)
    else:
        if not args.out or args.samples < 1 or not 1 <= args.concurrency <= 8:
            parser.error('Provide output, positive samples and concurrency 1–8')
        asyncio.run(run(args))


if __name__ == '__main__':
    main()
