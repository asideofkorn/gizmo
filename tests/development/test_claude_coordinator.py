"""Synthetic checks for the Claude Code coordinator. Runs no model."""
from datetime import datetime
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parents[2] / "tools"
sys.path.insert(0, str(HERE))
spec = importlib.util.spec_from_file_location('claude_coordinator', HERE / 'claude_coordinator.py')
coordinator = importlib.util.module_from_spec(spec); spec.loader.exec_module(coordinator)


class CoordinatorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for role in ('operator', 'proposer', 'reviewer'):
            (self.root / role).mkdir()
            (self.root / role / 'postgres.json').write_text(json.dumps(
                {'backend': 'postgresql', 'format': 1, 'workspace': 'fiction', 'dsn_env': 'FICTION_DSN', 'role': role}))
        self.workers = {}
        for role, model in (('proposer', 'claude-opus-5-5'), ('reviewer', 'claude-fable-5-2')):
            path = self.root / f'{role}.json'
            path.write_text(json.dumps({'role': role, 'profile_root': str(self.root / role), 'worker_id': role + '-1',
                                        'model': model, 'effort': 'medium', 'gizmo_core': '/bin/false', 'dsn_env': 'FICTION_DSN',
                                        'claude': '/bin/false', 'max_turns': 20, 'timebox_seconds': 600, 'daily_dispatch_cap': 6, 'max_mcp_output_tokens': 100000}))
            path.chmod(0o600)
            self.workers[role] = str(path)
        self.prompt = self.root / 'prompt.txt'; self.prompt.write_text('Coordinate the fictional workspace.'); self.prompt.chmod(0o600)

    def config(self, **extra):
        path = self.root / 'coordinator.json'
        path.write_text(json.dumps({'profile_root': str(self.root / 'operator'), 'model': 'claude-opus-5-5', 'effort': 'medium',
                                    'gizmo_core': '/bin/false', 'dsn_env': 'FICTION_DSN', 'claude': '/nonexistent/claude',
                                    'max_turns': 60, 'timebox_seconds': 1800, 'prompt_file': str(self.prompt),
                                    'state_dir': str(self.root / 'state'), 'runs_dir': str(self.root / 'runs'),
                                    'worker_ledger': str(self.root / 'ledger'), 'worker_configs': self.workers,
                                    'dispatcher': str(HERE / 'claude_dispatch.py'), 'python': sys.executable,
                                    'max_dispatches_per_run': 2, 'max_mcp_output_tokens': 100000, **extra}))
        path.chmod(0o600)
        return path

    def test_allowlist_is_exact_and_excludes_dangerous_operator_tools(self):
        config = coordinator.load_config(self.config())
        mcp, command = coordinator.build(config, 'coord-test', 0)
        allowed = command[command.index('--allowedTools') + 1].split(',')
        mcp_tools = {a.split('__')[-1] for a in allowed if a.startswith('mcp__gizmo-operator__')}
        self.assertEqual(mcp_tools, set(coordinator.OPERATOR_TOOLS))
        for forbidden in ('bootstrap_domain', 'rollback_domain', 'rollback_claim_repair', 'requeue_evolution_work',
                          'capture_input', 'withdraw_input', 'correct_record', 'execute_operation', 'confirm_identity'):
            self.assertNotIn(forbidden, mcp_tools)
        shell = [a for a in allowed if a.startswith('Bash(')]
        self.assertEqual(shell, [f'Bash({sys.executable} {HERE / "claude_dispatch.py"} run:*)'])
        self.assertEqual(command[command.index('--tools') + 1], 'Bash,Read,Write,Edit')
        self.assertEqual(command[command.index('--model') + 1], 'claude-opus-5-5')
        self.assertEqual(command[command.index('--permission-mode') + 1], 'dontAsk')
        self.assertIn('--strict-mcp-config', command)
        added = [command[i + 1] for i, part in enumerate(command) if part == '--add-dir']
        spill = str(coordinator.dispatch.results_dir(self.root / 'runs' / 'coord-test'))
        self.assertEqual(added, [str((self.root / 'state').resolve()), str((self.root / 'ledger').resolve()), spill])
        self.assertIn(f'Read(/{spill}/**)', allowed)
        self.assertEqual(mcp['mcpServers']['gizmo-operator']['args'][-3:], ['--write', '--execute', 'serve'])
        self.assertIn('at most 2 dispatches', command[-1])

    def test_rejects_fallback_wrong_profile_loose_files_and_mismatched_caps(self):
        with self.assertRaises(SystemExit):
            coordinator.load_config(self.config(fallback_model='other'))
        with self.assertRaises(SystemExit):
            coordinator.load_config(self.config(profile_root=str(self.root / 'proposer')))
        with self.assertRaises(SystemExit):
            coordinator.load_config(self.config(max_dispatches_per_run=0))
        self.prompt.chmod(0o644)
        with self.assertRaises(SystemExit):
            coordinator.load_config(self.config())
        self.prompt.chmod(0o600)
        reviewer = json.loads(Path(self.workers['reviewer']).read_text()); reviewer['daily_dispatch_cap'] = 9
        Path(self.workers['reviewer']).write_text(json.dumps(reviewer))
        with self.assertRaises(SystemExit):
            coordinator.load_config(self.config())

    def run_coordinator(self, **extra):
        env = {**os.environ, 'FICTION_DSN': 'host=/nonexistent'}
        return subprocess.run([sys.executable, str(HERE / 'claude_coordinator.py'), 'run', '--config', str(self.config(**extra))],
                              capture_output=True, text=True, env=env)

    def fake_gizmo(self, revision):
        script = self.root / f'gizmo-{revision}'
        script.write_text('#!/bin/sh\necho \'{"revision": "%s", "work_counts": {"ready": 0}}\'\n' % revision)
        script.chmod(0o700)
        return str(script)

    def test_skips_without_launching_when_the_daily_cap_is_used(self):
        ledger = self.root / 'ledger'
        for n in range(6):
            (ledger / f'd-{n}').mkdir(parents=True)
            (ledger / f'd-{n}' / 'dispatch.json').write_text(json.dumps(
                {'started_at': datetime.now().astimezone().isoformat(), 'status': 'needs_receipt_verification'}))
        result = self.run_coordinator()
        self.assertEqual(result.returncode, 0, result.stderr)
        log = [json.loads(l) for l in (self.root / 'runs' / 'coordinator-log.jsonl').read_text().splitlines()]
        self.assertEqual(log[-1]['status'], 'skipped_daily_cap')
        self.assertEqual([p.name for p in (self.root / 'runs').iterdir() if p.is_dir()], [])

    def test_skips_without_a_model_session_when_nothing_changed_since_an_idle_run(self):
        gizmo = self.fake_gizmo('pg:1')
        config = coordinator.load_config(self.config(gizmo_core=gizmo))
        runs = self.root / 'runs'; runs.mkdir()
        (runs / coordinator.IDLE_FILE).write_text(json.dumps(
            {'fingerprint': coordinator.state_fingerprint(config), 'recorded_epoch': __import__('time').time()}))
        result = self.run_coordinator(gizmo_core=gizmo)
        self.assertEqual(result.returncode, 0, result.stderr)
        log = [json.loads(l) for l in (runs / 'coordinator-log.jsonl').read_text().splitlines()]
        self.assertEqual(log[-1]['status'], 'skipped_no_change')
        self.assertEqual([p.name for p in runs.iterdir() if p.is_dir()], [])

    def test_runs_when_work_changed_or_the_idle_snapshot_is_old_or_unreadable(self):
        import time as clock
        config = coordinator.load_config(self.config(gizmo_core=self.fake_gizmo('pg:1')))
        runs = self.root / 'runs'; runs.mkdir()
        old = coordinator.state_fingerprint(config)
        (runs / coordinator.IDLE_FILE).write_text(json.dumps({'fingerprint': old, 'recorded_epoch': clock.time()}))
        changed = coordinator.state_fingerprint(coordinator.load_config(self.config(gizmo_core=self.fake_gizmo('pg:2'))))
        self.assertNotEqual(old, changed)
        self.assertFalse(coordinator.nothing_new(runs, changed, clock.time()))
        self.assertFalse(coordinator.nothing_new(runs, old, clock.time() + coordinator.FORCE_FULL_RUN_SECONDS + 1))
        self.assertFalse(coordinator.nothing_new(runs, None, clock.time()))
        self.assertTrue(coordinator.nothing_new(runs, old, clock.time()))
        # A changed snapshot launches a real run (here the fictional claude binary is missing, so it fails).
        self.run_coordinator(gizmo_core=self.fake_gizmo('pg:2'))
        self.assertTrue([p for p in runs.iterdir() if p.is_dir() and p.name.startswith('coord-')],
                        'a changed snapshot starts a real run instead of skipping')

    def test_timebox_must_fit_its_dispatches_and_bash_outlasts_the_longest_worker(self):
        margin = coordinator.DISPATCH_MARGIN_SECONDS
        config = coordinator.load_config(self.config())
        self.assertEqual(config['bash_timeout_ms'], (600 + margin) * 1000)
        coordinator.load_config(self.config(timebox_seconds=2 * (600 + margin)))
        with self.assertRaises(SystemExit):
            coordinator.load_config(self.config(timebox_seconds=2 * (600 + margin) - 1))

    def test_session_gets_a_bash_limit_longer_than_claude_codes_ten_minutes(self):
        for role in ('proposer', 'reviewer'):
            worker = json.loads(Path(self.workers[role]).read_text()); worker['timebox_seconds'] = 1200
            Path(self.workers[role]).write_text(json.dumps(worker))
        claude = self.root / 'fake-claude'
        claude.write_text('#!/bin/sh\nenv | grep ^BASH_ | sort > bash-env.txt\n')
        claude.chmod(0o700)
        self.run_coordinator(gizmo_core=self.fake_gizmo('pg:3'), claude=str(claude), timebox_seconds=3600)
        [seen] = list((self.root / 'runs').glob('coord-*/bash-env.txt'))
        limit = str((1200 + coordinator.DISPATCH_MARGIN_SECONDS) * 1000)
        self.assertEqual(seen.read_text().split(), [f'BASH_DEFAULT_TIMEOUT_MS={limit}', f'BASH_MAX_TIMEOUT_MS={limit}'])

    def test_skips_while_another_run_holds_the_lock(self):
        runs = self.root / 'runs'; runs.mkdir()
        holder = open(runs / '.coordinator.lock', 'w'); fcntl.flock(holder, fcntl.LOCK_EX)
        self.addCleanup(holder.close)
        result = self.run_coordinator()
        self.assertEqual(result.returncode, 0, result.stderr)
        log = [json.loads(l) for l in (runs / 'coordinator-log.jsonl').read_text().splitlines()]
        self.assertEqual(log[-1]['status'], 'skipped_already_running')


if __name__ == '__main__':
    unittest.main()
