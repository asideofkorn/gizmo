"""Prepare and exercise fictional reviewed ontology cycles with actual native workers.

The operator's fixture review is scripted and recorded as such; it is not a
claim that production schema promotion is automatic or that a human reviewed it.
"""
import argparse
import copy
import hashlib
import importlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from uuid import uuid4

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]


def op():
    return uuid4().hex


def git(root, *args):
    return subprocess.run(['git', '-C', str(root), *args], capture_output=True, text=True, check=True).stdout


def write(path, value):
    path.write_text(json.dumps(value, indent=2))


def seed(root, case, Core, Evolution):
    root.mkdir()
    (root / '.gizmo-workspace').touch()
    git(root, 'init', '-q')
    git(root, 'add', '.')
    git(root, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', 'fictional seed')
    core = Core(root, writable=True)
    captured = core.capture_input(operation_id=op(), title='Fictional source', input_type='observation',
        content=case['source'], coverage='full', author='Fictional source publisher', captured='2026-12-03',
        tags=['fictional', 'ontology-evaluation'], expected_revision=core.discover()['revision'])
    reviewer = Evolution(root, writable=True, can_execute=True)
    reviewer.bootstrap_domain(op(), case['domain'], case['initial_contract'], 'Reviewed initial fictional contract',
                              reviewer.discover_evolution()['revision'])
    ids = []
    for claim in case['claims']:
        fields = {k: copy.deepcopy(v) for k, v in claim.items() if k != 'locator'}
        source = {'source_id': captured['result']['source_id'], 'revision': captured['revision'], 'locator': claim['locator']}
        result = reviewer.capture_claim(operation_id=op(), domain=case['domain'], subject=case['subject'],
            sources=[source], expected_revision=reviewer.discover_evolution()['revision'], **fields)
        ids.append(result['result']['claim_id'])
    return {'source': captured['result']['source_id'], 'claim_ids': ids,
            'before': reviewer.query_domain(case['domain']), 'discovery': reviewer.discover_evolution()}


class PrivateTrace:
    """Wrap the native process boundary only for this qualification, never save env."""
    def __init__(self, directory, execute):
        self.directory, self.execute, self.count = directory, execute, 0
        directory.mkdir()

    def __call__(self, args, *, input, cwd, env, timeout):
        self.count += 1
        path = self.directory / f'call-{self.count}'; path.mkdir()
        (path / 'prompt.json').write_text(input)
        write(path / 'invocation.json', {'args': args, 'timeout_seconds': timeout})
        try:
            result = self.execute(args, input=input, cwd=cwd, env=env, timeout=timeout)
        except subprocess.TimeoutExpired:
            write(path / 'result.json', {'status': 'timeout'})
            raise
        (path / 'stdout.jsonl').write_text(result.stdout)
        (path / 'stderr.log').write_text(result.stderr)
        write(path / 'result.json', {'exit': result.returncode})
        return result


def review_projection(proposal, seeded, oracle):
    """Independent fixture oracle: check migration meaning, not just schema fit.

    This evaluator implements only the reviewed declarative rename/wrap grammar.
    The expected projected values are fixed independently, outside worker input.
    """
    rows = {c['claim_id']: c for c in seeded['before']['matches'] + seeded['before']['provisional']}
    transformed, predicates = [], set()
    contract = proposal.get('contract', {})
    for claim_id in seeded['claim_ids']:
        claim = rows.get(claim_id)
        if claim is None:
            return {'passed': False, 'reason': 'missing_seed_claim'}
        value = copy.deepcopy(claim['value']); predicate = claim['predicate']
        migration = contract.get('migrations', {}).get(predicate)
        if migration:
            predicate = migration['predicate']
            if 'wrap' in migration:
                value = {migration['wrap']: value}
        transformed.append(value); predicates.add(predicate)
    validation = proposal.get('validation', {})
    checks = {'server_preservation_passed': validation.get('passed') is True and not validation.get('lost_claim_ids'),
              'server_resolved_gap': bool(validation.get('resolved_claim_ids')),
              'expected_meaning_preserved': transformed == oracle['projected_values'],
              'no_unsupported_predicates': set(contract.get('predicates', {})) == predicates}
    return {'passed': all(checks.values()), 'checks': checks,
            'review_kind': 'scripted_independent_fixture_oracle', 'human_review': False,
            'claim_truth_verification': 'not_established'}


def run_case(folder, case, Core, Evolution, worker_module, client, max_jobs=8, timeout=120, total_seconds=300,
             review_oracle=None):
    folder.mkdir()
    baseline, candidate = folder / 'baseline', folder / 'candidate'
    seeded = seed(baseline, case, Core, Evolution)
    shutil.copytree(baseline, candidate)
    write(folder / 'seed.json', seeded)
    worker = Evolution(candidate, writable=True, worker_id=f'fixture-{client}')
    reviewer = Evolution(candidate, writable=True, can_execute=True)
    original_execute = worker_module._execute
    worker_module._execute = PrivateTrace(folder / 'worker-traces', original_execute)
    try:
        worker_result = worker_module.run(worker, client=client, max_jobs=max_jobs, timeout=timeout,
                                          total_seconds=total_seconds)
    finally:
        worker_module._execute = original_execute
    write(folder / 'worker.json', worker_result)
    discovery = reviewer.discover_evolution(domain=case['domain'])
    write(folder / 'before-review.json', discovery)
    candidates = [c for c in discovery['candidates'] if c['status'] == 'awaiting_review']
    promoted, review = None, None
    if review_oracle is None:
        review_oracle = json.loads((HERE / 'review_oracle.json').read_text())['cases'][case['id']]
    if len(candidates) == 1:
        proposal = candidates[0]
        review = review_projection(proposal, seeded, review_oracle)
        # Independent fixed fixture oracle gates test-only review; no worker self-approval.
        if review['passed']:
            promoted = reviewer.review_domain_change(op(), proposal['candidate_id'], True,
                'Scripted independent fixture review: projected values match fixed source-derived oracle, preserve claims and resolve model gap. Not production human review or independent truth verification.',
                reviewer.discover_evolution()['revision'])
    after = reviewer.query_domain(case['domain'])
    write(folder / 'after.json', after)
    write(folder / 'promotion.json', promoted)
    write(folder / 'fixture-review.json', review)
    before_ids = {c['claim_id'] for c in seeded['before']['matches'] + seeded['before']['provisional']}
    after_ids = {c['claim_id'] for c in after['matches'] + after['provisional']}
    before_rows = {c['claim_id']: c for c in seeded['before']['matches'] + seeded['before']['provisional']}
    after_rows = {c['claim_id']: c for c in after['matches'] + after['provisional']}
    metadata_preserved = before_ids == after_ids and all(
        all(before_rows[c].get(k) == after_rows[c].get(k) for k in ('subject','sources','effective_from','effective_to','protected','origin','original_authors'))
        for c in before_ids)
    values_match = all(after_rows[c]['value'] == value for c,value in zip(seeded['claim_ids'],review_oracle['projected_values'])) if before_ids == after_ids else False
    completed = promoted is not None and len(after['matches']) > len(seeded['before']['matches']) and metadata_preserved and values_match
    report = {'client': client, 'case': case['id'], 'completed': completed,
              'worker': worker_result, 'promoted': promoted is not None, 'claims_preserved': before_ids == after_ids,
              'metadata_preserved': metadata_preserved, 'projected_values_match_oracle': values_match, 'fixture_review': review,
              'before_schema_fit': len(seeded['before']['matches']), 'after_schema_fit': len(after['matches']),
              'source_gaps': len(after['gaps']), 'scripted_fixture_review': True,
              'semantic_truth_verified': False, 'semantic_review_required': True,
              'workspaces': {'baseline': str(baseline), 'candidate': str(candidate)}}
    write(folder / 'report.json', report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runtime', type=Path, required=True, help='Frozen installed runtime directory')
    parser.add_argument('--fixtures', type=Path, default=HERE / 'fixtures.json')
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--review-oracle', type=Path, default=HERE / 'review_oracle.json')
    parser.add_argument('--client', choices=['codex', 'claude'], required=True)
    parser.add_argument('--repeats', type=int, choices=range(1, 11), default=5)
    parser.add_argument('--max-jobs', type=int, default=8)
    parser.add_argument('--timeout', type=int, default=120)
    parser.add_argument('--total-seconds', type=int, default=300)
    args = parser.parse_args()
    runtime, output = args.runtime.resolve(strict=True), args.out.resolve()
    if output.exists() or output.is_relative_to(REPO):
        parser.error('Output must be a new private directory outside the repository')
    os.umask(0o077)
    output.mkdir(parents=True)
    sys.path.insert(0, str(runtime))
    Core = importlib.import_module('core').Core
    Evolution = importlib.import_module('evolution').Evolution
    worker = importlib.import_module('evolution_worker')
    fixture = json.loads(args.fixtures.read_text())
    review_oracle = json.loads(args.review_oracle.read_text())
    if fixture['fixture_version'] != review_oracle['fixture_version']:
        parser.error('Fixture and review oracle versions differ')
    fingerprint = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in runtime.glob('*.py')}
    write(output / 'manifest.json', {'runtime': fingerprint, 'fixture_sha256': hashlib.sha256(args.fixtures.read_bytes()).hexdigest(),
        'runner_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        'review_oracle_sha256': hashlib.sha256(args.review_oracle.read_bytes()).hexdigest(), 'client': args.client, 'repeats': args.repeats})
    reports, workspace_runs = [], []
    for repeat in range(1, args.repeats + 1):
        mapping = {}
        for case in fixture['cases']:
            folder = output / f'{case["id"]}-{repeat}'
            result = run_case(folder, case, Core, Evolution, worker, args.client,
                              args.max_jobs, args.timeout, args.total_seconds, review_oracle['cases'][case['id']])
            reports.append(result)
            mapping[case['id']] = result['workspaces']
            print(json.dumps({k: result[k] for k in ('client','case','completed','promoted','claims_preserved','before_schema_fit','after_schema_fit')}), flush=True)
        workspace_runs.append(mapping)
        write(output / f'workspaces-{repeat}.json', mapping)
        write(output / 'workspaces.json', {'repetitions': workspace_runs})
    unchanged = fingerprint == {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in runtime.glob('*.py')}
    write(output / 'report.json', {'runs': reports, 'runtime_unchanged': unchanged, 'semantic_review_required': True})
    if not unchanged:
        raise SystemExit('Runtime changed during native worker qualification')


if __name__ == '__main__':
    main()
