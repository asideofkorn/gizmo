"""Reclassify preserved native traces after the narrow Codex startup-notice fix.

Never changes raw output, original scores, answer keys or value/citation grading.
"""
import argparse
from collections import defaultdict
import json
from pathlib import Path

import run


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--results', type=Path, required=True)
    args = parser.parse_args()
    root = args.results.resolve(strict=True)
    if root.is_relative_to(run.REPO):
        parser.error('Use private native results outside the repository')
    groups = defaultdict(list)
    for folder in sorted(root.iterdir()):
        original = folder / 'report.json'
        if not folder.is_dir() or not original.is_file():
            continue
        config = json.loads((folder / 'mcp.json').read_text())['mcpServers']['gizmo-core']
        core, workspace = Path(config['args'][0]), Path(config['args'][2])
        expected = run.tools_for(core, workspace)
        client = folder.name.split('-', 1)[0]
        rows = []
        for line in (folder / 'events.jsonl').read_text().splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:
                rows.append({'type': 'harness_parse_error'})
        parsed = run.parse_trace(client, rows, expected)
        report = json.loads(original.read_text())
        report.update(completed=report['exit'] == 0 and parsed['complete'] and bool((folder / 'answer.md').read_text()),
                      isolation=parsed['isolation'], integrity_pass=report['workspace_unchanged'] and parsed['isolation'])
        report['regrade'] = {'reason': 'Known skip_host_skill_discovery startup notice is informational, not tool access',
            'original_report_sha256': run.digest(original), 'trace_sha256': run.digest(folder / 'events.jsonl'),
            'parser_sha256': run.digest(Path(run.__file__)), 'regrader_sha256': run.digest(__file__),
            'unchanged_answer_and_oracle_scores': True, 'native_rerun': False}
        (folder / 'report-regraded.json').write_text(json.dumps(report, indent=2))
        case_arm = folder.name[len(client)+1:].rsplit('-', 1)[0]
        case, arm = case_arm.rsplit('-', 1)
        groups[f'{client}/{case}/{arm}'].append(report)
    summary = {'groups': {key: run.qualify(rows) for key, rows in groups.items()},
        'scope': 'Parser-only regrade; original reports and native traces preserved'}
    (root / 'report-regraded.json').write_text(json.dumps(summary, indent=2))
    print(json.dumps(summary, indent=2))


if __name__ == '__main__':
    main()
