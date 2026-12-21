"""Run one bounded Gizmo coordinator pass as a pinned headless Claude Code session.

Replaces the Codex operator automation. A launch agent runs it on a schedule:

    python claude_coordinator.py plan --config coordinator.json
    python claude_coordinator.py run  --config coordinator.json

The coordinator session gets the operator MCP profile with an explicit tool
allowlist, exactly one shell command (this release's dispatcher `run`), and file
access only to its own state folder and the worker ledger. It never claims worker
jobs itself. Before starting Claude it skips the run when the workers' daily
dispatch cap is already used, and a lock keeps runs from overlapping. Each run is
limited to `max_dispatches_per_run` dispatches, enforced by the dispatcher, and a
hard wall-clock timebox that stops the whole process group. As for workers, a
reported model different from the pin is a violation.
"""
import argparse
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
import claude_dispatch as dispatch  # noqa: E402  (same release tools folder)

OPERATOR_TOOLS = (
    # Reads
    'get_backend_identity', 'discover', 'discover_evolution', 'get_evolution_batch', 'list_claim_repairs',
    'query_domain', 'get_extraction_coverage', 'get_input_passage', 'get_context', 'find_input_captures',
    'get_capture_receipt',
    # The only coordinator mutations
    'enqueue_evolution_batch', 'nominate_domain', 'request_claim_repair', 'review_domain_change', 'close_evolution_batch',
)
REQUIRED = {'profile_root', 'model', 'effort', 'gizmo_core', 'dsn_env', 'claude', 'max_turns', 'timebox_seconds',
            'prompt_file', 'state_dir', 'runs_dir', 'worker_ledger', 'worker_configs', 'dispatcher', 'python',
            'max_dispatches_per_run', 'max_mcp_output_tokens'}


def private(path):
    if Path(path).stat().st_mode & 0o077:
        raise SystemExit(f'{path} must not be group/world accessible (chmod 600).')


def load_config(path):
    private(path)
    config = json.loads(Path(path).read_text())
    missing = REQUIRED - set(config)
    if missing:
        raise SystemExit('Coordinator config is missing: ' + ', '.join(sorted(missing)))
    if 'fallback_model' in config:
        raise SystemExit('Fallback models are not permitted.')
    if type(config['max_dispatches_per_run']) is not int or config['max_dispatches_per_run'] < 1:
        raise SystemExit('max_dispatches_per_run must be a positive integer.')
    dispatch.check_output_tokens(config)
    profile = json.loads((Path(config['profile_root']) / 'postgres.json').read_text())
    if profile.get('role') != 'operator' or profile.get('dsn_env') != config['dsn_env']:
        raise SystemExit('The coordinator needs the operator profile with the same DSN variable.')
    private(config['prompt_file'])
    workers = {role: dispatch.load_config(file) for role, file in config['worker_configs'].items()}
    if set(workers) != {'proposer', 'reviewer'} or any(c['role'] != r for r, c in workers.items()):
        raise SystemExit('worker_configs must name the proposer and reviewer role configs.')
    caps = {c['daily_dispatch_cap'] for c in workers.values()}
    if len(caps) != 1:
        raise SystemExit('Worker configs must share one daily_dispatch_cap.')
    config['daily_dispatch_cap'] = caps.pop()
    # The coordinator runs each dispatch as one Bash call, so its timebox must fit a full run of dispatches,
    # and its Bash limit must outlast the longest worker; Claude Code's own cap is 10 minutes.
    longest = max(c['timebox_seconds'] for c in workers.values())
    needed = config['max_dispatches_per_run'] * (longest + DISPATCH_MARGIN_SECONDS)
    if config['timebox_seconds'] < needed:
        raise SystemExit(f'timebox_seconds must be at least {needed}: {config["max_dispatches_per_run"]} dispatches '
                         f'of up to {longest} s each, plus {DISPATCH_MARGIN_SECONDS} s apiece.')
    config['bash_timeout_ms'] = (longest + DISPATCH_MARGIN_SECONDS) * 1000
    return config


def absolute(path):
    """Claude Code permission rules name absolute paths with a leading //."""
    return '/' + str(Path(path).resolve())


def build(config, run_id, used_today):
    mcp = {'mcpServers': {'gizmo-operator': {
        'type': 'stdio', 'command': config['gizmo_core'],
        'args': ['--workspace', config['profile_root'], '--write', '--execute', 'serve'],
        'env': {'GIZMO_CALL_LOG': 'off'}}}}
    state, ledger = absolute(config['state_dir']), absolute(config['worker_ledger'])
    allowed = [f'mcp__gizmo-operator__{name}' for name in OPERATOR_TOOLS]
    spill = dispatch.results_dir(Path(config['runs_dir']) / run_id)  # this session's saved large tool results
    allowed += [f'Bash({config["python"]} {config["dispatcher"]} run:*)',
                f'Read({state}/**)', f'Write({state}/**)', f'Edit({state}/**)', f'Read({ledger}/**)', f'Read(/{spill}/**)']
    header = (f'COORDINATOR RUN {run_id}. Started {datetime.now().astimezone().isoformat(timespec="minutes")}. '
              f'Worker dispatches used today: {used_today} of {config["daily_dispatch_cap"]}. '
              f'This run may launch at most {config["max_dispatches_per_run"]} dispatches; the dispatcher refuses more '
              f'(exit 4, refused_run_limit) and refuses past the daily cap (exit 3, refused_daily_cap). Both mean nothing ran: '
              f'record them and stop dispatching for this run. Dispatch with exactly: {config["python"]} {config["dispatcher"]} run '
              f'--config <role config> --work-id <exact work ID> --dispatch-id <new opaque ID> --ledger {config["worker_ledger"]} '
              f'where <role config> is {config["worker_configs"]["proposer"]} or {config["worker_configs"]["reviewer"]}.\n\n')
    prompt = header + Path(config['prompt_file']).read_text()
    command = [config['claude'], '--restricted', '--setting-sources', '', '--settings', json.dumps(dispatch.SETTINGS),
               '--strict-mcp-config', '--mcp-config', '{MCP_CONFIG}', '--no-chrome', '--disable-slash-commands',
               # Restricted mode confines file tools to working directories; the allow rules still scope access.
               '--add-dir', str(Path(config['state_dir']).resolve()), '--add-dir', str(Path(config['worker_ledger']).resolve()),
               '--add-dir', str(spill),
               '--tools', 'Bash,Read,Write,Edit', '--permission-mode', 'dontAsk', '--allowedTools', ','.join(allowed),
               '--model', config['model'], '--effort', config['effort'], '--max-turns', str(config['max_turns']),
               '--no-session-persistence', '--output-format', 'stream-json', '--verbose', '-p', prompt]
    return mcp, command


def log(runs, record):
    with open(runs / 'coordinator-log.jsonl', 'a') as file:
        file.write(json.dumps(record) + '\n')


IDLE_FILE = 'idle-state.json'
DISPATCH_MARGIN_SECONDS = 120  # the dispatcher's own start-up and receipt checks around a worker's timebox
FORCE_FULL_RUN_SECONDS = 12 * 3600  # still look for new material at least twice a day


def state_fingerprint(config, env=None):
    """A model-free snapshot of what the coordinator acts on: Evolution revision, work counts and the
    batch manifest. None when Gizmo can't be read, which never causes a skip."""
    try:
        out = subprocess.run([config['gizmo_core'], '--workspace', config['profile_root'], 'call',
                              'discover_evolution', '{"include_details": false}'],
                             capture_output=True, text=True, timeout=120, env=env)
        data = json.loads(out.stdout)
        data = data.get('result', data)
        digest = hashlib.sha256(json.dumps([data['revision'], data.get('work_counts')], sort_keys=True).encode())
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return None
    manifest = Path(config['state_dir']) / 'batch-state.json'
    digest.update(manifest.read_bytes() if manifest.exists() else b'')
    return digest.hexdigest()


def nothing_new(runs, fingerprint, now_epoch):
    """Skip when the last full run started no workers and nothing it acts on has changed since."""
    try:
        idle = json.loads((runs / IDLE_FILE).read_text())
    except (OSError, ValueError):
        return False
    return (fingerprint is not None and idle.get('fingerprint') == fingerprint
            and now_epoch - idle.get('recorded_epoch', 0) < FORCE_FULL_RUN_SECONDS)


def run(args):
    config = load_config(args.config)
    if not os.environ.get(config['dsn_env']):
        raise SystemExit('The configured DSN environment variable is unset.')
    runs = Path(config['runs_dir']).resolve()
    runs.mkdir(parents=True, mode=0o700, exist_ok=True)
    lock = open(runs / '.coordinator.lock', 'w')
    now = datetime.now(timezone.utc).isoformat()
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log(runs, {'time': now, 'status': 'skipped_already_running'})
        return 0
    used = dispatch.dispatches_today(Path(config['worker_ledger']))
    if used >= config['daily_dispatch_cap']:
        log(runs, {'time': now, 'status': 'skipped_daily_cap', 'dispatches_today': used})
        return 0
    if nothing_new(runs, state_fingerprint(config), time.time()):
        log(runs, {'time': now, 'status': 'skipped_no_change',
                   'note': 'No new work since the last run that started no workers; no model session started.'})
        return 0
    run_id = 'coord-' + datetime.now().strftime('%Y%m%d-%H%M') + '-' + uuid.uuid4().hex[:6]
    folder = runs / run_id
    folder.mkdir(mode=0o700)
    mcp, command = build(config, run_id, used)
    dispatch.results_dir(folder).mkdir(parents=True, mode=0o700, exist_ok=True)  # --add-dir needs it to exist
    mcp['mcpServers']['gizmo-operator']['env'][config['dsn_env']] = os.environ[config['dsn_env']]
    config_path = folder / 'mcp.json'
    descriptor = os.open(config_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, 'w') as file:
        json.dump(mcp, file)
    command = [str(config_path) if part == '{MCP_CONFIG}' else part for part in command]
    record = {'run_id': run_id, 'requested_model': config['model'], 'requested_effort': config['effort'],
              'core_build': dispatch.core_build(config['gizmo_core']),
              'started_at': now, 'dispatches_today_before': used, 'status': 'running'}
    (folder / 'run.json').write_text(json.dumps(record, indent=2) + '\n')
    env = dispatch.session_env(config, os.environ, {'GIZMO_CLAUDE_DISPATCH_ENABLED': '1', 'GIZMO_COORDINATOR_RUN_ID': run_id,
                                                    'GIZMO_COORDINATOR_RUN_LIMIT': str(config['max_dispatches_per_run']),
                                                    'BASH_DEFAULT_TIMEOUT_MS': str(config['bash_timeout_ms']),
                                                    'BASH_MAX_TIMEOUT_MS': str(config['bash_timeout_ms'])})
    begin = time.monotonic()
    # Own process group, so a timeout also stops any dispatcher and worker it started.
    proc = subprocess.Popen(command, cwd=folder, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, start_new_session=True)
    try:
        stdout, stderr = proc.communicate(timeout=config['timebox_seconds'])
        code = proc.returncode
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGTERM)
        try:
            stdout, stderr = proc.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            stdout, stderr = proc.communicate()
        code = 'timeout'
    (folder / 'stream.jsonl').write_text(stdout or '')
    (folder / 'stderr.log').write_text(stderr or '')
    os.unlink(config_path)  # contains the DSN value; never retained
    summary = dispatch.summarize(stdout or '', config['model'])
    record.update(summary, exit_code=code, wall_seconds=round(time.monotonic() - begin, 1),
                  finished_at=datetime.now(timezone.utc).isoformat(),
                  dispatches_this_run=dispatch.dispatches_in_run(Path(config['worker_ledger']), run_id),
                  status='completed' if code == 0 and summary['model_pin_honoured'] else 'failed')
    if summary['model_pin_honoured'] is False:
        record['violation'] = 'reported model differs from the pin'
    (folder / 'run.json').write_text(json.dumps(record, indent=2) + '\n')
    log(runs, {k: record.get(k) for k in ('run_id', 'started_at', 'status', 'exit_code', 'model_pin_honoured',
                                           'dispatches_this_run', 'num_turns', 'wall_seconds', 'core_build',
                                           'tokens', 'cost_usd_list_estimate')})
    idle = runs / IDLE_FILE
    if record['status'] == 'completed' and not record['dispatches_this_run']:
        # Snapshot after the run, so its own bookkeeping doesn't count as new work next time.
        fingerprint = state_fingerprint(config)
        if fingerprint:
            idle.write_text(json.dumps({'fingerprint': fingerprint, 'run_id': run_id,
                                        'recorded_epoch': time.time()}) + '\n')
    else:
        idle.unlink(missing_ok=True)
    print(json.dumps({k: record.get(k) for k in ('run_id', 'status', 'exit_code', 'init_model', 'model_pin_honoured',
                                                  'dispatches_this_run', 'tool_errors', 'num_turns')}, indent=2))
    return 0 if record['status'] == 'completed' else 1


def plan(args):
    config = load_config(args.config)
    used = dispatch.dispatches_today(Path(config['worker_ledger']))
    mcp, command = build(config, 'coord-plan', used)
    print(json.dumps({'mcp_config': mcp, 'command': command[:-1] + ['<prompt>'], 'dispatches_today': used,
                      'daily_dispatch_cap': config['daily_dispatch_cap']}, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='command', required=True)
    for name in ('plan', 'run'):
        sub.add_parser(name).add_argument('--config', required=True)
    args = parser.parse_args()
    raise SystemExit(plan(args) or 0 if args.command == 'plan' else run(args))


if __name__ == '__main__':
    main()
