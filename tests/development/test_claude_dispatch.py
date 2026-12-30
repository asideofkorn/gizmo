"""Synthetic checks for the prepared (disabled) Claude Code dispatcher. Runs no model."""
import importlib.util
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('claude_dispatch', Path(__file__).resolve().parents[2] / 'tools' / 'claude_dispatch.py')
dispatch = importlib.util.module_from_spec(spec); spec.loader.exec_module(dispatch)


class DispatchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for role in ('proposer', 'reviewer'):
            (self.root / role).mkdir()
            (self.root / role / 'postgres.json').write_text(json.dumps(
                {'backend': 'postgresql', 'format': 1, 'workspace': 'fiction', 'dsn_env': 'FICTION_DSN', 'role': role}))

    def config(self, role='proposer', **extra):
        path = self.root / (role + '.json')
        path.write_text(json.dumps({'role': role, 'profile_root': str(self.root / role), 'worker_id': role + '-1',
                                    'model': 'claude-opus-5-5', 'effort': 'medium', 'gizmo_core': '/bin/false',
                                    'dsn_env': 'FICTION_DSN', 'claude': '/bin/false', 'max_turns': 12,
                                    'timebox_seconds': 600, 'daily_dispatch_cap': 6, 'max_mcp_output_tokens': 100000, **extra}))
        path.chmod(0o600)
        return path

    def test_command_pins_model_scopes_tools_and_has_no_fallback(self):
        mcp, command = dispatch.build(dispatch.load_config(self.config('reviewer')), 'ew-fiction', 'dispatch-1')
        self.assertEqual(command[command.index('--model') + 1], 'claude-opus-5-5')
        self.assertEqual(command[command.index('--effort') + 1], 'medium')
        self.assertNotIn('--fallback-model', command)
        allowed = command[command.index('--allowedTools') + 1].split(',')
        self.assertNotIn('mcp__gizmo-reviewer__checkpoint_evolution_work', allowed)
        self.assertFalse(any('apply_identity' in tool for tool in allowed))
        self.assertIn('--repair-reviewer', mcp['mcpServers']['gizmo-reviewer']['args'])
        self.assertNotIn('FICTION_DSN', json.dumps(mcp))  # the DSN value is injected only at run time
        self.assertIn('ew-fiction', command[-1])
        self.assertIn('model claude-opus-5-5, effort medium, no fallback model', command[-1])
        self.assertIn('campaign cap 6 worker dispatches per day', command[-1])
        # The only built-in tool is Read, confined to this dispatch's own saved-results folder.
        workdir = self.root / 'ledger' / 'dispatch-1'
        mcp, command = dispatch.build(dispatch.load_config(self.config('proposer')), 'ew-fiction', 'dispatch-1', workdir)
        spill = dispatch.results_dir(workdir)
        self.assertEqual(command[command.index('--tools') + 1], 'Read')
        self.assertEqual(command[command.index('--add-dir') + 1], str(spill))
        self.assertTrue(str(spill).startswith(str(Path.home() / '.claude' / 'projects') + '/-'))
        builtin = [a for a in command[command.index('--allowedTools') + 1].split(',') if not a.startswith('mcp__')]
        self.assertEqual(builtin, [f'Read(/{spill}/**)'])

    def test_refuses_fallback_mismatched_role_loose_permissions_and_unsafe_ids(self):
        with self.assertRaises(SystemExit):dispatch.load_config(self.config(fallback_model='other'))
        with self.assertRaises(SystemExit):dispatch.load_config(self.config(profile_root=str(self.root / 'reviewer')))
        loose = self.config(); loose.chmod(0o644)
        with self.assertRaises(SystemExit):dispatch.load_config(loose)
        with self.assertRaises(SystemExit):dispatch.build(dispatch.load_config(self.config()), 'ew fiction; rm', 'd-1')

    def test_run_is_disabled_without_explicit_enablement(self):
        env = {k: v for k, v in os.environ.items() if k != 'GIZMO_CLAUDE_DISPATCH_ENABLED'}
        result = subprocess.run([sys.executable, str(Path(dispatch.__file__)), 'run', '--config', str(self.config()),
                                 '--work-id', 'ew-fiction', '--dispatch-id', 'dispatch-1', '--ledger', str(self.root / 'ledger')],
                                env=env, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('not enabled', result.stderr)
        self.assertFalse((self.root / 'ledger').exists())

    def test_daily_cap_is_required_and_positive(self):
        for bad in (None, 0, -1, '6', 2.5, True):
            path = self.config()
            data = json.loads(path.read_text())
            if bad is None:
                del data['daily_dispatch_cap']
            else:
                data['daily_dispatch_cap'] = bad
            path.write_text(json.dumps(data))
            with self.subTest(cap=bad), self.assertRaises(SystemExit):
                dispatch.load_config(path)

    def write_dispatch(self, ledger, name, started_at, status='needs_receipt_verification'):
        (ledger / name).mkdir(parents=True)
        (ledger / name / 'dispatch.json').write_text(json.dumps({'dispatch_id': name, 'started_at': started_at, 'status': status}))

    def test_daily_cap_counts_today_across_roles_but_not_refusals(self):
        from datetime import datetime, timedelta, timezone
        ledger = self.root / 'ledger'
        now = datetime.now().astimezone()
        for n in range(3):
            self.write_dispatch(ledger, f'today-{n}', now.astimezone(timezone.utc).isoformat())
        self.write_dispatch(ledger, 'today-refused', now.isoformat(), status='refused_daily_cap')
        self.write_dispatch(ledger, 'yesterday', (now - timedelta(days=1)).isoformat())
        self.assertEqual(dispatch.dispatches_today(ledger, now), 3)
        (ledger / 'corrupt').mkdir(); (ledger / 'corrupt' / 'dispatch.json').write_text('{not json')
        self.assertEqual(dispatch.dispatches_today(ledger, now), 4)

    def test_run_refuses_at_the_cap_before_launching_anything(self):
        from datetime import datetime
        ledger = self.root / 'ledger'
        for n in range(2):
            self.write_dispatch(ledger, f'earlier-{n}', datetime.now().astimezone().isoformat())
        env = {**os.environ, 'GIZMO_CLAUDE_DISPATCH_ENABLED': '1', 'FICTION_DSN': 'host=/nonexistent'}
        result = subprocess.run([sys.executable, str(Path(dispatch.__file__)), 'run', '--config',
                                 str(self.config(daily_dispatch_cap=2, claude='/nonexistent/claude')),
                                 '--work-id', 'ew-fiction', '--dispatch-id', 'dispatch-capped', '--ledger', str(ledger)],
                                capture_output=True, text=True, env=env)
        self.assertEqual(result.returncode, dispatch.REFUSED_DAILY_CAP, result.stderr)
        record = json.loads((ledger / 'dispatch-capped' / 'dispatch.json').read_text())
        self.assertEqual((record['status'], record['dispatches_today']), ('refused_daily_cap', 2))
        self.assertFalse((ledger / 'dispatch-capped' / 'mcp.json').exists())
        self.assertEqual(dispatch.dispatches_today(ledger), 2)

    def test_coordinator_run_limit_refuses_further_dispatches_in_that_run(self):
        from datetime import datetime
        ledger = self.root / 'ledger'
        now = datetime.now().astimezone().isoformat()
        for n in range(2):
            (ledger / f'run-a-{n}').mkdir(parents=True)
            (ledger / f'run-a-{n}' / 'dispatch.json').write_text(json.dumps(
                {'dispatch_id': f'run-a-{n}', 'started_at': now, 'status': 'needs_receipt_verification', 'coordinator_run_id': 'run-a'}))
        self.assertEqual(dispatch.dispatches_in_run(ledger, 'run-a'), 2)
        self.assertEqual(dispatch.dispatches_in_run(ledger, 'run-b'), 0)
        env = {**os.environ, 'GIZMO_CLAUDE_DISPATCH_ENABLED': '1', 'FICTION_DSN': 'host=/nonexistent',
               'GIZMO_COORDINATOR_RUN_ID': 'run-a', 'GIZMO_COORDINATOR_RUN_LIMIT': '2'}
        result = subprocess.run([sys.executable, str(Path(dispatch.__file__)), 'run', '--config', str(self.config(claude='/nonexistent/claude')),
                                 '--work-id', 'ew-fiction', '--dispatch-id', 'run-a-third', '--ledger', str(ledger)],
                                capture_output=True, text=True, env=env)
        self.assertEqual(result.returncode, dispatch.REFUSED_RUN_LIMIT, result.stderr)
        record = json.loads((ledger / 'run-a-third' / 'dispatch.json').read_text())
        self.assertEqual((record['status'], record['coordinator_run_id']), ('refused_run_limit', 'run-a'))
        self.assertEqual(dispatch.dispatches_today(ledger), 2)  # refusals never count toward the daily cap

    def test_summary_tolerates_plain_text_event_messages(self):
        stream = '\n'.join(json.dumps(r) for r in [
            {'type': 'system', 'subtype': 'init', 'model': 'claude-opus-5-5'},
            {'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'name': 'mcp__gizmo-proposer__claim_evolution_work'}]}},
            {'type': 'system', 'subtype': 'permission_denied', 'tool_name': 'Bash', 'message': 'Permission to use Bash has been denied.'},
            {'type': 'result', 'subtype': 'success', 'num_turns': 2, 'modelUsage': {'claude-opus-5-5': {}}}])
        summary = dispatch.summarize(stream, 'claude-opus-5-5')
        self.assertEqual(summary['tool_sequence'], ['claim_evolution_work'])
        self.assertTrue(summary['model_pin_honoured'])

    def test_session_env_pins_mcp_output_limit_and_drops_gizmo_variables(self):
        config = dispatch.load_config(self.config())
        env = dispatch.session_env(config, {'PATH': '/bin', 'FICTION_DSN': 'dsn', 'GIZMO_CLAUDE_DISPATCH_ENABLED': '1',
                                            'MAX_MCP_OUTPUT_TOKENS': '5'}, {'EXTRA': 'x'})
        self.assertEqual(env, {'PATH': '/bin', 'FICTION_DSN': 'dsn', 'MAX_MCP_OUTPUT_TOKENS': '100000', 'EXTRA': 'x',
                               'ANTHROPIC_DEFAULT_HAIKU_MODEL': config['model']})
        for bad in (24999, 200001, '100000'):
            with self.subTest(tokens=bad), self.assertRaises(SystemExit):
                dispatch.load_config(self.config(max_mcp_output_tokens=bad))

    def test_background_calls_use_the_pinned_model_whatever_the_parent_exports(self):
        config = dispatch.load_config(self.config())
        env = dispatch.session_env(config, {'CLAUDE_CODE_EMIT_TOOL_USE_SUMMARIES': '1', 'ANTHROPIC_SMALL_FAST_MODEL': 'claude-small',
                                            'ANTHROPIC_DEFAULT_HAIKU_MODEL': 'claude-small'})
        self.assertEqual(env, {'MAX_MCP_OUTPUT_TOKENS': '100000', 'ANTHROPIC_DEFAULT_HAIKU_MODEL': config['model']})

    def test_a_second_model_beside_the_pin_is_still_a_violation(self):
        stream = '\n'.join(json.dumps(row) for row in (
            {'type': 'system', 'subtype': 'init', 'model': 'claude-opus-5-5'},
            {'type': 'result', 'subtype': 'success', 'modelUsage': {'claude-opus-5-5': {}, 'claude-small': {}}}))
        self.assertFalse(dispatch.summarize(stream, 'claude-opus-5-5')['model_pin_honoured'])

    def test_reported_model_mismatch_is_a_violation(self):
        stream = '\n'.join(json.dumps(row) for row in (
            {'type': 'system', 'subtype': 'init', 'model': 'claude-other', 'claude_code_version': 'x'},
            {'type': 'result', 'subtype': 'success', 'modelUsage': {'claude-other': {}}}))
        self.assertFalse(dispatch.summarize(stream, 'claude-opus-5-5')['model_pin_honoured'])
        ok = stream.replace('claude-other', 'claude-opus-5-5')
        self.assertTrue(dispatch.summarize(ok, 'claude-opus-5-5')['model_pin_honoured'])
        # Another model in the usage counts even when the session never reported its own.
        usage_only = json.dumps({'type': 'result', 'subtype': 'success', 'modelUsage': {'claude-other': {}}})
        self.assertFalse(dispatch.summarize(usage_only, 'claude-opus-5-5')['model_pin_honoured'])

    def test_session_that_never_started_fails_without_a_pin_violation(self):
        # Claude Code exits before its init event: no model ran, so nothing ran on another model.
        for stream in ('', 'Error: could not start\n'):
            with self.subTest(stream=stream):
                self.assertIsNone(dispatch.summarize(stream, 'claude-opus-5-5')['model_pin_honoured'])
        ledger = self.root / 'ledger'
        claude = self.root / 'claude'
        claude.write_text('#!/bin/sh\necho "could not start" >&2\nexit 1\n')
        claude.chmod(0o700)
        env = {**os.environ, 'GIZMO_CLAUDE_DISPATCH_ENABLED': '1', 'FICTION_DSN': 'host=/nonexistent', 'HOME': str(self.root)}
        env.pop('GIZMO_COORDINATOR_RUN_ID', None)
        result = subprocess.run([sys.executable, str(Path(dispatch.__file__)), 'run', '--config', str(self.config(claude=str(claude))),
                                 '--work-id', 'ew-fiction', '--dispatch-id', 'dispatch-unstarted', '--ledger', str(ledger)],
                                capture_output=True, text=True, env=env)
        self.assertEqual(result.returncode, 1, result.stderr)
        record = json.loads((ledger / 'dispatch-unstarted' / 'dispatch.json').read_text())
        self.assertEqual(record['status'], 'failed', result.stderr)
        self.assertIsNone(record['model_pin_honoured'])
        self.assertNotIn('violation', record)


class UsageTests(unittest.TestCase):
    def test_tokens_and_list_cost_are_kept_from_the_result_event(self):
        stream = "\n".join(json.dumps(r) for r in (
            {"type": "system", "subtype": "init", "model": "claude-opus-5-5"},
            {"type": "result", "subtype": "success", "num_turns": 3, "total_cost_usd": 0.42, "duration_ms": 9000,
             "duration_api_ms": 4000, "usage": {"input_tokens": 7, "output_tokens": 300, "cache_read_input_tokens": 1000,
                                               "cache_creation_input_tokens": 50, "service_tier": "standard"}}))
        summary = dispatch.summarize(stream, "claude-opus-5-5")
        self.assertEqual(summary["tokens"], {"input_tokens": 7, "output_tokens": 300, "cache_creation_input_tokens": 50,
                                             "cache_read_input_tokens": 1000})
        self.assertEqual((summary["cost_usd_list_estimate"], summary["model_duration_ms"]), (0.42, 4000))
        self.assertIsNone(dispatch.summarize("", "claude-opus-5-5")["tokens"])

    def test_core_build_comes_from_the_release_stamp(self):
        with tempfile.TemporaryDirectory() as temp:
            venv = Path(temp) / "venv"
            stamp = venv / "lib" / "python3.12" / "site-packages" / "gizmo_core" / "runtime" / "BUILD.json"
            stamp.parent.mkdir(parents=True)
            stamp.write_text(json.dumps({"version": "0.9.0.dev8", "source_commit": "abc1234", "source_dirty": False}))
            (venv / "bin").mkdir()
            (venv / "bin" / "gizmo-core").write_text("")
            self.assertEqual(dispatch.core_build(str(venv / "bin" / "gizmo-core")), "0.9.0.dev8+abc1234")
            self.assertIsNone(dispatch.core_build(str(Path(temp) / "missing" / "bin" / "gizmo-core")))


if __name__ == '__main__':
    unittest.main()
