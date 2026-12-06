"""Paired release regression gate over the frozen MCP replay and source oracle."""
import argparse
import json
from pathlib import Path
import statistics


def median(rows, key):
    values = [row[key] for row in rows if row.get(key) is not None]
    return statistics.median(values) if values else None


def compare(before, after):
    if not before.get('complete', True) or not after.get('complete', True):
        raise ValueError('An interrupted replay is not a completed comparison')
    if before['fixture_sha256'] != after['fixture_sha256'] or set(before['cases']) != set(after['cases']):
        raise ValueError('Only identical fixture manifests/calls may be compared')
    regressions, rows = [], []
    for name, candidate in after['cases'].items():
        baseline = before['cases'][name]
        quality = sum(bool(r['failures']) for r in candidate['rows'])
        if quality:
            regressions.append(f'{name}: {quality} evidence/uncertainty failures')
        for mode in ('process_cold', 'warm', 'concurrent'):
            b = baseline['summary'][mode]; a = candidate['summary'][mode]
            # Baseline-informed coarse alert, not an SLO: 50% plus 10ms noise floor.
            if a['median_ms'] > b['median_ms'] * 1.5 + 10:
                regressions.append(f'{name}/{mode}: latency regression')
            rows.append({'case': name, 'mode': mode, 'before_n': b['n'], 'after_n': a['n'],
                         'before_ms': b['median_ms'], 'after_ms': a['median_ms'],
                         'before_bytes': b['median_result_bytes'], 'after_bytes': a['median_result_bytes'],
                         **{prefix + '_server_ms': median([r for r in arm['metrics'] if r.get('benchmark_mode') == mode], 'dispatch_to_ready_ms')
                            for prefix, arm in (('before', baseline), ('after', candidate))},
                         **{prefix + '_' + field: median([r['counts'] for r in arm['metrics'] if r.get('benchmark_mode') == mode], field)
                            for prefix, arm in (('before', baseline), ('after', candidate))
                            for field in ('git_calls', 'state_loads', 'blob_reads')}})
        for field in ('git_calls', 'state_loads', 'blob_reads'):
            bv = [r['counts'].get(field, 0) for r in baseline['metrics']]
            av = [r['counts'].get(field, 0) for r in candidate['metrics']]
            if bv and av and statistics.median(av) > statistics.median(bv) * 1.1 + 2:
                regressions.append(f'{name}: {field} work regression')
    return {'passed': not regressions, 'regressions': regressions, 'rows': rows,
            'quality': {prefix: {'n': sum(len(c['rows']) for c in arm['cases'].values()),
                                'passed': sum(not r['failures'] for c in arm['cases'].values() for r in c['rows'])}
                        for prefix, arm in (('before', before), ('after', after))}}


def overhead(on, off):
    if not on.get('complete') or not off.get('complete'):
        raise ValueError('Overhead requires completed runs')
    if on.get('fixture_sha256') != off.get('fixture_sha256') or not on.get('code_digest') or on['code_digest'] != off.get('code_digest'):
        raise ValueError('Overhead requires identical fixtures and runtime builds')
    if not on.get('metrics_enabled') or off.get('metrics_enabled'):
        raise ValueError('Expected metrics-on then metrics-off arms')
    rows=[]
    for name, case in on['cases'].items():
        for mode, enabled in case['summary'].items():
            disabled=off['cases'][name]['summary'][mode]
            if enabled['n'] != disabled['n']:
                raise ValueError('Overhead sample counts differ')
            delta=enabled['median_ms']-disabled['median_ms']
            rows.append({'case':name, 'mode':mode, 'n_per_arm':enabled['n'],
                         'on_ms':enabled['median_ms'], 'off_ms':disabled['median_ms'],
                         'delta_ms':delta, 'delta_percent':100*delta/disabled['median_ms']})
    return {'method':'Sequential on/off descriptive medians; includes noise, not a randomized causal estimate', 'rows':rows}



def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('before', type=Path); parser.add_argument('after', type=Path)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--metrics-off', type=Path)
    args = parser.parse_args()
    result = compare(json.loads(args.before.read_text()), json.loads(args.after.read_text()))
    if args.metrics_off:
        result['overhead'] = overhead(json.loads(args.after.read_text()), json.loads(args.metrics_off.read_text()))
    args.out.write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps({'passed': result['passed'], 'regressions': result['regressions']}))
    raise SystemExit(not result['passed'])


if __name__ == '__main__': main()
